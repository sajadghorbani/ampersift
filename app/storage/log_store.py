"""Columnar UART log storage (live ring + file-backed) and filtered views.

Rows are addressed by an absolute sequence number ``seq`` that never changes
for a row, even after old rows are trimmed from the live store - so UI
selections stay valid while the log scrolls.

Every row keeps its source identity (``source_id``).  Times are session ns.
"""
from __future__ import annotations

import re
import struct
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..core.ringarray import GrowArray, RingArray

FLAG_PARTIAL = 1      # flushed without a line terminator (idle timeout)
FLAG_DECODE_ERR = 2   # contained undecodable bytes (replaced)
FLAG_TRUNCATED = 4    # line exceeded the maximum length and was split
FLAG_NOTICE = 8       # application notice (connect/disconnect), not target output

# ---- severity, parsed from the message text (derived on demand; nothing is stored)
LEVEL_NAMES = ["", "TRACE", "DEBUG", "INFO", "WARN", "ERROR"]
_LEVEL_TOKENS = {"trace": 1, "vrb": 1, "verbose": 1, "dbg": 2, "debug": 2, "inf": 3, "info": 3, "wrn": 4, "warn": 4,
                 "warning": 4, "err": 5, "error": 5, "fatal": 5, "crit": 5, "critical": 5}
_LEVEL_RX = re.compile(r"(?:^|[\[<(])\s*(trace|vrb|verbose|dbg|debug|inf|info|wrn|warn|warning|err|error|fatal|crit|critical)"
                       r"\s*(?:[\]>):]|)", re.IGNORECASE)
_ESP_RX = re.compile(r"^([EWIDV]) \(\d+\)")           # ESP-IDF: "E (1234) tag: ..."
_ESP = {"E": 5, "W": 4, "I": 3, "D": 2, "V": 1}


def detect_level(text: str) -> int:
    """0 = no severity marker; 1 TRACE .. 5 ERROR.  Looks only at the start of the line (``<inf>``, ``[WARN]``,
    ``ERROR:``, ``E (123) tag``) so words inside a message do not count."""
    head = text[:28]
    m = _LEVEL_RX.search(head)
    if m:
        return _LEVEL_TOKENS[m.group(1).lower()]
    m = _ESP_RX.match(head)
    return _ESP[m.group(1)] if m else 0


REC_HEADER = struct.Struct("<IqB")        # payload length, t_ns, flags
IDX_DTYPE = np.dtype([("t", "<i8"), ("off", "<i8")])


@dataclass
class LogRow:
    seq: int
    t_ns: int
    source_id: str
    text: str
    flags: int = 0


class LogStoreBase:
    """Common read API used by the UI, search and analysis."""

    source_ids: List[str]

    # -- to implement
    @property
    def start(self) -> int: ...
    @property
    def end(self) -> int: ...
    def times(self, a: int, b: int) -> np.ndarray: ...
    def source_indices(self, a: int, b: int) -> np.ndarray: ...
    def flag_values(self, a: int, b: int) -> np.ndarray: ...
    def texts(self, a: int, b: int) -> List[str]: ...

    # -- shared
    def __len__(self) -> int:
        return self.end - self.start

    def time_of(self, seq: int) -> Optional[int]:
        t = self.times(seq, seq + 1)
        return int(t[0]) if len(t) else None

    def get(self, seq: int) -> Optional[LogRow]:
        if not (self.start <= seq < self.end):
            return None
        t = self.times(seq, seq + 1)
        s = self.source_indices(seq, seq + 1)
        f = self.flag_values(seq, seq + 1)
        tx = self.texts(seq, seq + 1)
        if not len(t) or not tx:
            return None
        return LogRow(seq, int(t[0]), self.source_ids[int(s[0])], tx[0], int(f[0]))

    def source_name_index(self, source_id: str) -> int:
        try:
            return self.source_ids.index(source_id)
        except ValueError:
            return -1

    def lower_bound(self, t_ns: float, a: Optional[int] = None, b: Optional[int] = None) -> int:
        """Seq of the first row with time >= t_ns (binary search over the retained rows)."""
        lo = self.start if a is None else max(a, self.start)
        hi = self.end if b is None else min(b, self.end)
        while lo < hi:
            mid = (lo + hi) // 2
            t = self.times(mid, mid + 1)
            if len(t) == 0:
                break
            if t[0] < t_ns:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def nearest_rows(self, t_ns: float, k: int = 3, source_ids: Optional[Sequence[str]] = None,
                     scan: int = 4000) -> List[int]:
        """Seqs of the ``k`` rows closest in time to ``t_ns`` (optionally per-source filter).

        With a source filter the search scans a bounded neighbourhood around the
        insertion point so the call stays O(scan) on huge logs.
        """
        if self.end <= self.start:
            return []
        i = self.lower_bound(t_ns)
        lo = max(self.start, i - scan)
        hi = min(self.end, i + scan)
        t = self.times(lo, hi)
        if len(t) == 0:
            return []
        seqs = np.arange(lo, lo + len(t))
        if source_ids is not None:
            idx = [self.source_name_index(s) for s in source_ids]
            keep = np.isin(self.source_indices(lo, lo + len(t)), [j for j in idx if j >= 0])
            t, seqs = t[keep], seqs[keep]
        if len(t) == 0:
            return []
        order = np.argsort(np.abs(t.astype(np.float64) - t_ns), kind="stable")[:k]
        return [int(seqs[j]) for j in order]

    def search(self, pattern: str, *, regex: bool = False, case: bool = False,
               source_ids: Optional[Sequence[str]] = None, a: Optional[int] = None,
               b: Optional[int] = None, cancel: Optional[Callable[[], bool]] = None,
               chunk: int = 20_000, min_level: int = 0) -> np.ndarray:
        """Seqs of rows matching ``pattern`` (substring or regex) and, if ``min_level`` > 0, having at least that
        severity (unrated lines are excluded then). Scans in chunks, cancellable."""
        a = self.start if a is None else max(a, self.start)
        b = self.end if b is None else min(b, self.end)
        matcher = compile_matcher(pattern, regex, case)
        want = None
        if source_ids is not None:
            want = np.array([self.source_name_index(s) for s in source_ids], dtype=np.int64)
        out: List[np.ndarray] = []
        pos = a
        while pos < b:
            if cancel is not None and cancel():
                break
            end = min(b, pos + chunk)
            texts = self.texts(pos, end)
            if matcher is None:
                hits = np.arange(len(texts), dtype=np.int64)
            else:
                hits = np.fromiter((i for i, s in enumerate(texts) if matcher(s)), dtype=np.int64)
            if min_level and len(hits):
                hits = np.fromiter((i for i in hits if detect_level(texts[int(i)]) >= min_level), dtype=np.int64)
            if want is not None and len(hits):
                src = self.source_indices(pos, pos + len(texts))
                hits = hits[np.isin(src[hits], want)]
            if len(hits):
                out.append(hits + pos)
            pos = end
        return np.concatenate(out) if out else np.empty(0, dtype=np.int64)


def compile_matcher(pattern: str, regex: bool, case: bool) -> Optional[Callable[[str], bool]]:
    """Return a predicate, or None for an empty pattern (matches everything)."""
    if not pattern:
        return None
    if regex:
        rx = re.compile(pattern, 0 if case else re.IGNORECASE)
        return lambda s: rx.search(s) is not None
    if case:
        return lambda s: pattern in s
    needle = pattern.lower()
    return lambda s: needle in s.lower()


class LogStore(LogStoreBase):
    """Bounded in-memory live log shared by all UART sources."""

    def __init__(self, max_lines: int = 500_000) -> None:
        self.lock = threading.RLock()
        self.max_lines = int(max_lines)
        self._t = RingArray(self.max_lines, np.int64)
        self._src = RingArray(self.max_lines, np.uint16)
        self._flags = RingArray(self.max_lines, np.uint8)
        self._text: List[str] = []
        self._text_base = 0
        self.source_ids: List[str] = []
        self._last_t = 0
        self.version = 0

    @property
    def start(self) -> int:
        return self._t.start

    @property
    def end(self) -> int:
        return self._t.end

    def register_source(self, source_id: str) -> int:
        with self.lock:
            if source_id not in self.source_ids:
                self.source_ids.append(source_id)
            return self.source_ids.index(source_id)

    def append(self, t_ns: int, source_id: str, text: str, flags: int = 0) -> int:
        with self.lock:
            si = self.register_source(source_id)
            t = max(int(t_ns), self._last_t)    # keep time column sorted; hub reorders upstream
            self._last_t = t
            seq = self._t.end
            self._t.append(np.array([t], dtype=np.int64))
            self._src.append(np.array([si], dtype=np.uint16))
            self._flags.append(np.array([flags], dtype=np.uint8))
            self._text.append(text)
            extra = len(self._text) - self.max_lines
            if extra > max(1024, self.max_lines // 10):
                del self._text[:extra]
                self._text_base += extra
            self.version += 1
            return seq

    def times(self, a: int, b: int) -> np.ndarray:
        with self.lock:
            return self._t.read(a, b)

    def source_indices(self, a: int, b: int) -> np.ndarray:
        with self.lock:
            return self._src.read(a, b).astype(np.int64)

    def flag_values(self, a: int, b: int) -> np.ndarray:
        with self.lock:
            return self._flags.read(a, b)

    def texts(self, a: int, b: int) -> List[str]:
        with self.lock:
            a = max(a, self.start)
            b = min(b, self.end)
            if b <= a:
                return []
            return self._text[a - self._text_base: b - self._text_base]

    def clear(self) -> None:
        with self.lock:
            lock = self.lock
            self.__init__(self.max_lines)
            self.lock = lock                 # waiters on the old lock must keep excluding new users


class FileLogStore(LogStoreBase):
    """Read-only merged view over per-source recorded log files."""

    def __init__(self, sources: Dict[str, Tuple[Path, Path]]) -> None:
        """``sources``: source_id -> (log_path, idx_path)."""
        self.source_ids = list(sources.keys())
        self._mm: List[Optional[np.ndarray]] = []
        t_parts, off_parts, local_parts, src_parts, flag_parts = [], [], [], [], []
        for si, sid in enumerate(self.source_ids):
            log_path, idx_path = sources[sid]
            data = np.memmap(log_path, dtype=np.uint8, mode="r") if log_path.exists() and log_path.stat().st_size else None
            self._mm.append(data)
            t, off = load_index(log_path, idx_path)
            if len(t) == 0:
                continue
            flags = np.empty(len(t), dtype=np.uint8)
            if data is not None:
                flags[:] = data[off + 12]
            else:
                flags[:] = 0
            t_parts.append(t)
            off_parts.append(off)
            local_parts.append(np.arange(len(t), dtype=np.int64))
            src_parts.append(np.full(len(t), si, dtype=np.uint16))
            flag_parts.append(flags)
        if t_parts:
            t = np.concatenate(t_parts)
            order = np.argsort(t, kind="stable")
            self._t = t[order]
            self._off = np.concatenate(off_parts)[order]
            self._src = np.concatenate(src_parts)[order]
            self._flags = np.concatenate(flag_parts)[order]
        else:
            self._t = np.empty(0, dtype=np.int64)
            self._off = np.empty(0, dtype=np.int64)
            self._src = np.empty(0, dtype=np.uint16)
            self._flags = np.empty(0, dtype=np.uint8)

    @property
    def start(self) -> int:
        return 0

    @property
    def end(self) -> int:
        return len(self._t)

    def times(self, a: int, b: int) -> np.ndarray:
        a, b = max(0, a), min(len(self._t), b)
        return self._t[a:b] if b > a else self._t[:0]

    def source_indices(self, a: int, b: int) -> np.ndarray:
        a, b = max(0, a), min(len(self._t), b)
        return self._src[a:b].astype(np.int64) if b > a else np.empty(0, dtype=np.int64)

    def flag_values(self, a: int, b: int) -> np.ndarray:
        a, b = max(0, a), min(len(self._t), b)
        return self._flags[a:b] if b > a else self._flags[:0]

    def texts(self, a: int, b: int) -> List[str]:
        a, b = max(0, a), min(len(self._t), b)
        out: List[str] = []
        for i in range(a, b):
            data = self._mm[int(self._src[i])]
            off = int(self._off[i])
            n = int.from_bytes(bytes(data[off:off + 4]), "little")
            out.append(bytes(data[off + REC_HEADER.size: off + REC_HEADER.size + n]).decode("utf-8", errors="replace"))
        return out

    def close(self) -> None:
        self._mm = [None for _ in self._mm]


def load_index(log_path: Path, idx_path: Path) -> Tuple[np.ndarray, np.ndarray]:
    """(t_ns, offset) arrays for one source's log, repairing a short/missing index.

    The index file is a cache written next to the log.  After a crash it may lag
    behind the log; any records beyond it are recovered by scanning the log, and a
    trailing truncated record is discarded.
    """
    t = np.empty(0, dtype=np.int64)
    off = np.empty(0, dtype=np.int64)
    scan_from = 0
    if idx_path.exists() and idx_path.stat().st_size >= IDX_DTYPE.itemsize:
        n = idx_path.stat().st_size // IDX_DTYPE.itemsize
        arr = np.fromfile(idx_path, dtype=IDX_DTYPE, count=n)
        # verify the last indexed record really exists in the log
        size = log_path.stat().st_size if log_path.exists() else 0
        while len(arr):
            o = int(arr["off"][-1])
            if o + REC_HEADER.size <= size:
                with open(log_path, "rb") as fh:
                    fh.seek(o)
                    ln = REC_HEADER.unpack(fh.read(REC_HEADER.size))[0]
                if o + REC_HEADER.size + ln <= size:
                    break
            arr = arr[:-1]
        if len(arr):
            t, off = arr["t"].astype(np.int64), arr["off"].astype(np.int64)
            with open(log_path, "rb") as fh:
                fh.seek(int(off[-1]))
                ln = REC_HEADER.unpack(fh.read(REC_HEADER.size))[0]
            scan_from = int(off[-1]) + REC_HEADER.size + ln
    if log_path.exists():
        size = log_path.stat().st_size
        if size > scan_from:
            ts, offs = [], []
            with open(log_path, "rb") as fh:
                fh.seek(scan_from)
                buf = fh.read()
            pos = 0
            while pos + REC_HEADER.size <= len(buf):
                ln, tn, _fl = REC_HEADER.unpack_from(buf, pos)
                if pos + REC_HEADER.size + ln > len(buf):
                    break                      # truncated tail record: discard
                ts.append(tn)
                offs.append(scan_from + pos)
                pos += REC_HEADER.size + ln
            if ts:
                t = np.concatenate((t, np.array(ts, dtype=np.int64)))
                off = np.concatenate((off, np.array(offs, dtype=np.int64)))
    return t, off


class LogView:
    """Filtered/searched projection of a log store with incremental refresh.

    ``rows`` holds matching sequence numbers (None means "every row", used for
    the unfiltered case so no index is materialised for huge logs).
    """

    def __init__(self, store: LogStoreBase) -> None:
        self.store = store
        self.source_ids: Optional[List[str]] = None
        self.pattern = ""
        self.regex = False
        self.case = False
        self.min_level = 0
        self._rows: Optional[GrowArray] = None
        self._scanned_to = store.start
        self._matcher: Optional[Callable[[str], bool]] = None
        self.error = ""

    @property
    def identity(self) -> bool:
        return self._rows is None

    def configure(self, source_ids: Optional[Sequence[str]], pattern: str, regex: bool, case: bool,
                  min_level: int = 0) -> None:
        self.source_ids = list(source_ids) if source_ids is not None else None
        self.pattern, self.regex, self.case = pattern, regex, case
        self.min_level = int(min_level)
        self.error = ""
        try:
            self._matcher = compile_matcher(pattern, regex, case)
        except re.error as exc:
            self.error = f"Invalid regular expression: {exc}"
            self._matcher = lambda s: False
        needs_index = bool(pattern) or self.source_ids is not None or self.min_level > 0
        self._rows = GrowArray(np.int64, 4096) if needs_index else None
        self._scanned_to = self.store.start

    def rebuild(self, cancel: Optional[Callable[[], bool]] = None) -> None:
        """Re-scan from the start of the store (call off the UI thread for big logs)."""
        self._scanned_to = self.store.start
        if self._rows is not None:
            self._rows = GrowArray(np.int64, 4096)
        self.refresh(cancel=cancel)

    def refresh(self, cancel: Optional[Callable[[], bool]] = None) -> Tuple[int, int]:
        """Process new rows / trim old ones. Returns (n_removed_from_head, n_appended)."""
        if self._rows is None:
            return 0, 0
        removed = 0
        start = self.store.start
        view = self._rows.view()
        if len(view):
            k = int(np.searchsorted(view, start, side="left"))
            if k:
                self._rows.trim_head(k)
                removed = k
        end = self.store.end
        pos = max(self._scanned_to, start)
        added = 0
        chunk = 20_000
        while pos < end:
            if cancel is not None and cancel():
                break
            e = min(end, pos + chunk)
            hits = self.store.search(self.pattern, regex=self.regex, case=self.case,
                                     source_ids=self.source_ids, a=pos, b=e, min_level=self.min_level)
            if self.error:
                hits = np.empty(0, dtype=np.int64)
            if len(hits):
                self._rows.append(hits)
                added += len(hits)
            pos = e
            self._scanned_to = pos
        return removed, added

    def __len__(self) -> int:
        if self._rows is None:
            return self.store.end - self.store.start
        return len(self._rows)

    def seq_at(self, row: int) -> int:
        if self._rows is None:
            return self.store.start + row
        return int(self._rows.view()[row]) if 0 <= row < len(self._rows) else -1

    def row_of_seq(self, seq: int) -> int:
        if self._rows is None:
            return seq - self.store.start
        v = self._rows.view()
        i = int(np.searchsorted(v, seq))
        return i if i < len(v) and v[i] == seq else -1

    def nearest_row(self, t_ns: float) -> int:
        """View row whose time is closest to ``t_ns`` (-1 if the view is empty)."""
        n = len(self)
        if n == 0:
            return -1
        lo, hi = 0, n
        while lo < hi:
            mid = (lo + hi) // 2
            t = self.store.time_of(self.seq_at(mid))
            if t is None or t < t_ns:
                lo = mid + 1
            else:
                hi = mid
        cand = [r for r in (lo - 1, lo) if 0 <= r < n]
        best, best_d = -1, None
        for r in cand:
            t = self.store.time_of(self.seq_at(r))
            if t is None:
                continue
            d = abs(t - t_ns)
            if best_d is None or d < best_d:
                best, best_d = r, d
        return best

    def rows_slice(self, r0: int, r1: int) -> List[LogRow]:
        out = []
        for r in range(max(0, r0), min(len(self), r1)):
            row = self.store.get(self.seq_at(r))
            if row is not None:
                out.append(row)
        return out
