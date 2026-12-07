"""ScopeStore: the waveform frames and roll data of one oscilloscope, and their recording files.

A scope delivers *frames* (5000 samples per channel around a trigger point) a few to some tens of times per second, or, in roll
mode, continuous *chunks*. The store keeps

* a ring of the newest frames (at most ``max_frames`` and ``max_bytes``) - ``latest``, ``frames_between``, ``frame_near``;
* a roll buffer: the newest ``roll_capacity`` samples per channel as the chunks that brought them - ``roll_window`` (decimated
  like ``SeriesStream.window``), ``roll_rows``.

Listeners ``fn(store, frame)`` are called after every frame or chunk (``frame.roll`` tells which); the recorder is one. A store
opened from a recording reads its frames from the file on demand (only an index is kept in memory) and holds all roll data.

Recording files (format in docs/RECORDING_FORMAT.md): ``scope/<id>.frames`` and ``scope/<id>.roll``, each the magic line
``AMPSCOPE1\\n`` followed by records ``uint32 LE header length | header JSON (UTF-8) | float32 LE samples, channel after channel``.
"""
from __future__ import annotations

import bisect
import collections
import itertools
import json
import struct
import threading
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

from ..devices.scope import ScopeFrame

MAGIC = b"AMPSCOPE1\n"
_LEN = struct.Struct("<I")
MAX_HEADER = 1 << 20


class ScopeStore:
    def __init__(self, source_id: str, name: str, color: str = "#ffd23f", max_frames: int = 200, max_bytes: int = 160 << 20,
                 roll_capacity: int = 2_000_000, meta: Optional[Dict] = None, keep_all: bool = False) -> None:
        self.source_id = source_id
        self.name = name
        self.color = color
        self.meta: Dict = dict(meta or {})
        self.max_frames = int(max_frames)
        self.max_bytes = int(max_bytes)
        self.roll_capacity = int(roll_capacity)
        self.keep_all = keep_all                        # a recording: never drop roll data
        self.version = 0                                # bumps on every change
        self.frames_total = 0                           # frames appended since the store was made
        self._lock = threading.RLock()
        self._frames: Deque[ScopeFrame] = collections.deque()
        self._bytes = 0
        self._roll: Deque[ScopeFrame] = collections.deque()
        self._roll_t0: Deque[int] = collections.deque()
        self._roll_n = 0
        self._file: Optional[FrameFile] = None         # frames of a recording (read on demand)
        self._listeners: List[Callable[["ScopeStore", ScopeFrame], None]] = []

    # ------------------------------------------------------------------ writing
    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn) -> None:
        if fn in self._listeners:
            self._listeners.remove(fn)

    def _notify(self, frame: ScopeFrame) -> None:
        for fn in list(self._listeners):
            try:
                fn(self, frame)
            except Exception:                           # a broken listener must never stop the acquisition
                pass

    def append(self, frame: ScopeFrame) -> None:
        """Add a frame (``frame.roll`` False) or a roll chunk (True)."""
        if frame.roll:
            self.append_roll(frame)
            return
        with self._lock:
            self._frames.append(frame)
            self._bytes += frame.nbytes
            while len(self._frames) > 1 and (len(self._frames) > self.max_frames or self._bytes > self.max_bytes):
                self._bytes -= self._frames.popleft().nbytes
            self.frames_total += 1
            self.version += 1
        self._notify(frame)

    def append_roll(self, chunk: ScopeFrame) -> None:
        with self._lock:
            self._roll.append(chunk)
            self._roll_t0.append(chunk.t0_ns)
            self._roll_n += chunk.n
            while not self.keep_all and len(self._roll) > 1 and self._roll_n - self._roll[0].n >= self.roll_capacity:
                self._roll_n -= self._roll.popleft().n
                self._roll_t0.popleft()
            self.version += 1
        self._notify(chunk)

    def clear_roll(self) -> None:
        with self._lock:
            self._roll.clear()
            self._roll_t0.clear()
            self._roll_n = 0
            self.version += 1

    # ------------------------------------------------------------------ frames
    @property
    def frame_count(self) -> int:
        with self._lock:
            return len(self._file.index) if self._file is not None else len(self._frames)

    def latest(self) -> Optional[ScopeFrame]:
        with self._lock:
            if self._file is not None:
                return self._file.load(len(self._file.index) - 1) if self._file.index else None
            return self._frames[-1] if self._frames else None

    def frame_times(self) -> List[Tuple[int, int]]:
        """(seq, trigger time ns) of every frame held, oldest first."""
        with self._lock:
            if self._file is not None:
                return [(e["seq"], e["t_ns"]) for e in self._file.index]
            return [(f.seq, f.t_ns) for f in self._frames]

    def frames_between(self, t0_ns: int, t1_ns: int, limit: int = 1000) -> List[ScopeFrame]:
        """The frames that overlap [t0_ns, t1_ns], oldest first (at most ``limit``, the newest of them)."""
        with self._lock:
            if self._file is not None:
                idx = [i for i, e in enumerate(self._file.index) if e["t_end_ns"] >= t0_ns and e["t0_ns"] <= t1_ns][-limit:]
                return [self._file.load(i) for i in idx]
            return [f for f in self._frames if f.t_end_ns >= t0_ns and f.t0_ns <= t1_ns][-limit:]

    def frame_near(self, t_ns: int) -> Optional[ScopeFrame]:
        """The frame whose trigger time is closest to ``t_ns``."""
        with self._lock:
            if self._file is not None:
                if not self._file.index:
                    return None
                i = min(range(len(self._file.index)), key=lambda k: abs(self._file.index[k]["t_ns"] - t_ns))
                return self._file.load(i)
            return min(self._frames, key=lambda f: abs(f.t_ns - t_ns)) if self._frames else None

    # ------------------------------------------------------------------ roll data
    @property
    def roll_samples(self) -> int:
        return self._roll_n

    def roll_range(self) -> Optional[Tuple[int, int]]:
        with self._lock:
            return (self._roll[0].t0_ns, self._roll[-1].t_end_ns) if self._roll else None

    def _roll_chunks(self, t0_ns: int, t1_ns: int) -> List[ScopeFrame]:
        i = max(0, bisect.bisect_right(self._roll_t0, t0_ns) - 1)
        out = []
        for c in itertools.islice(self._roll, i, None):   # indexing a deque is O(n): iterate instead
            if c.t0_ns > t1_ns:
                break
            if c.t_end_ns >= t0_ns:
                out.append(c)
        return out

    def roll_rows(self, t0_ns: int, t1_ns: int, channel: str) -> Tuple[np.ndarray, np.ndarray]:
        """(t_ns int64, volts float32) of the roll samples of ``channel`` in [t0_ns, t1_ns]; a channel that was off reads NaN."""
        with self._lock:
            chunks = self._roll_chunks(t0_ns, t1_ns)
        ts, vs = [], []
        for c in chunks:
            t = c.t0_ns + np.round(np.arange(c.n) * (1e9 / c.sample_rate)).astype(np.int64)
            v = c.channels.get(channel)
            v = np.full(c.n, np.nan, np.float32) if v is None else v
            m = (t >= t0_ns) & (t <= t1_ns)
            ts.append(t[m])
            vs.append(v[: c.n][m])
        if not ts:
            return np.empty(0, np.int64), np.empty(0, np.float32)
        return np.concatenate(ts), np.concatenate(vs)

    def roll_window(self, t0_ns: int, t1_ns: int, channel: str, max_points: int = 2000
                    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """``(t_ns, mean, lo, hi)`` of one channel's roll data over [t0, t1], at most ``max_points`` buckets (min / max per
        bucket, so spikes survive); with fewer samples every sample is returned (lo == hi == mean)."""
        t, v = self.roll_rows(t0_ns, t1_ns, channel)
        v = v.astype(np.float64)
        n = len(t)
        if n <= max_points or max_points < 2:
            return t, v, v, v
        edges = np.linspace(0, n, max_points + 1).astype(np.int64)
        starts = edges[:-1][edges[:-1] < edges[1:]]
        with np.errstate(all="ignore"):
            lo = np.fmin.reduceat(v, starts)
            hi = np.fmax.reduceat(v, starts)
            cnt = np.add.reduceat(~np.isnan(v), starts)
            mean = np.add.reduceat(np.where(np.isnan(v), 0.0, v), starts) / np.maximum(cnt, 1)
        mean[cnt == 0] = np.nan
        return t[starts], mean, lo, hi

    # ------------------------------------------------------------------ extent
    def time_range(self) -> Optional[Tuple[int, int]]:
        with self._lock:
            spans = []
            if self._file is not None and self._file.index:
                spans.append((self._file.index[0]["t0_ns"], self._file.index[-1]["t_end_ns"]))
            elif self._frames:
                spans.append((self._frames[0].t0_ns, self._frames[-1].t_end_ns))
            if self._roll:
                spans.append((self._roll[0].t0_ns, self._roll[-1].t_end_ns))
        if not spans:
            return None
        return min(s[0] for s in spans), max(s[1] for s in spans)

    def close(self) -> None:
        self._listeners.clear()
        if self._file is not None:
            self._file.close()


# ================================================================================================= files
def _record(frame: ScopeFrame, settings: Optional[dict]) -> bytes:
    names = list(frame.channels)
    head = {"seq": int(frame.seq), "t_ns": int(frame.t_ns), "rate": float(frame.sample_rate), "trig": int(frame.trigger_index),
            "channels": names, "lens": [int(len(frame.channels[n])) for n in names],
            "clipped": [bool(frame.clipped.get(n, False)) for n in names], "triggered": bool(frame.triggered),
            "roll": bool(frame.roll), "peak": bool(frame.peak)}
    if settings is not None:
        head["settings"] = settings
    hb = json.dumps(head, separators=(",", ":")).encode("utf-8")
    body = b"".join(np.ascontiguousarray(frame.channels[n], dtype="<f4").tobytes() for n in names)
    return _LEN.pack(len(hb)) + hb + body


def _frame_from(head: dict, data: bytes, settings: Optional[dict]) -> ScopeFrame:
    chans, pos = {}, 0
    for name, n in zip(head["channels"], head["lens"]):
        chans[name] = np.frombuffer(data, dtype="<f4", count=n, offset=pos).astype(np.float32)
        pos += 4 * n
    return ScopeFrame(t_ns=int(head["t_ns"]), sample_rate=float(head["rate"]), trigger_index=int(head["trig"]), channels=chans,
                      clipped=dict(zip(head["channels"], head.get("clipped", []))), triggered=bool(head.get("triggered", True)),
                      roll=bool(head.get("roll", False)), seq=int(head.get("seq", 0)), peak=bool(head.get("peak", False)),
                      settings=settings)


def scan_records(path: Path):
    """Yield ``(offset of the samples, header)`` of every complete record of a scope file (a truncated last record - an
    interrupted recording - is left out). Headers carry ``settings`` only when they changed; the scan fills them in."""
    with open(path, "rb") as fh:
        if fh.read(len(MAGIC)) != MAGIC:
            return
        size = path.stat().st_size
        settings = None
        while True:
            raw = fh.read(_LEN.size)
            if len(raw) < _LEN.size:
                return
            (hl,) = _LEN.unpack(raw)
            if hl > MAX_HEADER:
                return
            hb = fh.read(hl)
            if len(hb) < hl:
                return
            try:
                head = json.loads(hb.decode("utf-8"))
                nbytes = 4 * sum(int(n) for n in head["lens"])
            except (ValueError, KeyError, TypeError):
                return
            off = fh.tell()
            if off + nbytes > size:
                return
            settings = head.get("settings", settings)
            head["settings"] = settings
            yield off, head
            fh.seek(nbytes, 1)


class FrameFile:
    """Read access to a recorded ``.frames`` file: an index in memory, samples read when a frame is asked for."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.index: List[dict] = []
        for off, head in scan_records(self.path):
            n = max(head["lens"], default=0)
            t0 = int(round(head["t_ns"] - head["trig"] * 1e9 / head["rate"]))
            self.index.append({"off": off, "head": head, "seq": int(head.get("seq", 0)), "t_ns": int(head["t_ns"]), "t0_ns": t0,
                               "t_end_ns": int(round(t0 + n * 1e9 / head["rate"]))})
        self._fh = open(self.path, "rb") if self.index else None
        self._cache: "collections.OrderedDict[int, ScopeFrame]" = collections.OrderedDict()

    def load(self, i: int) -> ScopeFrame:
        if i in self._cache:
            self._cache.move_to_end(i)
            return self._cache[i]
        e = self.index[i]
        head = e["head"]
        self._fh.seek(e["off"])
        data = self._fh.read(4 * sum(head["lens"]))
        frame = _frame_from(head, data, head.get("settings"))
        self._cache[i] = frame
        while len(self._cache) > 16:
            self._cache.popitem(last=False)
        return frame

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


class ScopeWriter:
    """Writes a scope's frames (at most ``record_fps`` per second, none when ``record_frames`` is off) and all its roll data
    (store listener)."""

    def __init__(self, directory: Path, store: ScopeStore, on_error: Callable[[str], None], record_frames: bool = True,
                 record_fps: float = 5.0) -> None:
        self.store = store
        self.sid = store.source_id
        self.dir = Path(directory)
        self.on_error = on_error
        self.record_frames = bool(record_frames)
        self.min_gap_ns = int(1e9 / record_fps) if record_fps and record_fps > 0 else 0
        self.lock = threading.Lock()
        self.paused = False
        self.failed = False
        self.closed = False
        self.frames = 0
        self.roll_samples = 0
        self._last_ns: Optional[int] = None
        self._fh: Dict[str, object] = {}
        self._settings_written: Dict[str, object] = {}

    def _file(self, kind: str):
        fh = self._fh.get(kind)
        if fh is None:
            path = self.dir / f"{self.sid}.{kind}"
            new = not path.exists() or path.stat().st_size == 0
            fh = self._fh[kind] = open(path, "ab")
            if new:
                fh.write(MAGIC)
        return fh

    def __call__(self, store, frame: ScopeFrame) -> None:
        if self.paused or self.failed or self.closed:
            return
        kind = "roll" if frame.roll else "frames"
        if kind == "frames":
            if not self.record_frames:
                return
            if self._last_ns is not None and 0 <= frame.t_ns - self._last_ns < self.min_gap_ns:
                return
        with self.lock:
            try:
                prev = self._settings_written.get(kind)
                settings = frame.settings if frame.settings is not None and (prev is None or frame.settings is not prev
                                                                              and frame.settings != prev) else None
                self._file(kind).write(_record(frame, settings))
                if settings is not None:
                    self._settings_written[kind] = frame.settings
                if kind == "frames":
                    self.frames += 1
                    self._last_ns = frame.t_ns
                else:
                    self.roll_samples += frame.n
            except (OSError, ValueError) as exc:
                self.failed = True
                self.on_error(f"{self.sid}: {exc}")

    def flush(self) -> None:
        with self.lock:
            if self.closed:
                return
            for fh in self._fh.values():
                try:
                    fh.flush()
                except (OSError, ValueError) as exc:
                    self.failed = True
                    self.on_error(f"{self.sid}: {exc}")

    def close(self) -> dict:
        self.flush()
        with self.lock:
            self.closed = True
            for fh in self._fh.values():
                try:
                    fh.close()
                except OSError:
                    pass
        return {"frames": self.frames, "roll_samples": self.roll_samples}


def export_frame_csv(frame: ScopeFrame, path, extra: Optional[Dict[str, np.ndarray]] = None, wall0_s: float = 0.0) -> int:
    """Write one frame as CSV: ``time_s`` (from the trigger point), one column per channel in volts, then the ``extra`` columns
    (e.g. a math channel), with comment lines giving the trigger time, sample rate and trigger index. Returns the rows written."""
    cols = dict(frame.channels)
    cols.update(extra or {})
    names = list(cols)
    n = max((len(v) for v in cols.values()), default=0)
    data = np.full((n, len(names) + 1), np.nan)
    data[:, 0] = (np.arange(n) - frame.trigger_index) / frame.sample_rate
    for k, name in enumerate(names):
        v = np.asarray(cols[name], dtype=np.float64)
        data[: len(v), k + 1] = v
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(f"# trigger at {frame.t_ns / 1e9 + wall0_s:.9f} s, {frame.sample_rate:g} Sa/s, trigger index {frame.trigger_index}"
                 f"{', triggered' if frame.triggered else ', not triggered'}\n")
        fh.write(",".join(["time_s"] + [f"{nm}_V" for nm in names]) + "\n")
        np.savetxt(fh, data, delimiter=",", fmt="%.9g")
    return n


def open_scope_store(directory: Path, source_id: str, name: str, color: str = "#ffd23f", meta: Optional[Dict] = None) -> ScopeStore:
    """A store with a recording's frames (read on demand) and all its roll data."""
    store = ScopeStore(source_id, name, color=color, meta=meta, keep_all=True)
    fp = Path(directory) / f"{source_id}.frames"
    if fp.exists():
        store._file = FrameFile(fp)
        store.frames_total = len(store._file.index)
    rp = Path(directory) / f"{source_id}.roll"
    if rp.exists():
        with open(rp, "rb") as fh:
            for off, head in scan_records(rp):
                fh.seek(off)
                store.append_roll(_frame_from(head, fh.read(4 * sum(head["lens"])), head.get("settings")))
    return store
