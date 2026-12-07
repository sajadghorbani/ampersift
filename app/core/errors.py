"""Error taxonomy, per-source health, and the timestamped error log."""
from __future__ import annotations

import collections
import enum
import threading
from dataclasses import asdict, dataclass, field
from typing import Deque, Dict, List, Optional


class AcquisitionError(Exception):
    """Base class for adapter/worker failures. ``hint`` is shown to the user."""

    code = "acq_error"

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


class DeviceOpenError(AcquisitionError):
    code = "open_failed"


class DeviceDisconnected(AcquisitionError):
    code = "disconnected"


class DeviceProtocolError(AcquisitionError):
    code = "protocol"


class VoltageControlError(AcquisitionError):
    """Setting the PPK2 output voltage / DUT power was refused or failed."""

    code = "voltage"


class SourceState(str, enum.Enum):
    IDLE = "idle"                  # configured, not connected
    CONNECTING = "connecting"
    RUNNING = "running"
    STALLED = "stalled"            # connected but no data within the stall timeout
    RECONNECTING = "reconnecting"  # waiting to retry after a failure
    ERROR = "error"                # failed and not retrying
    STOPPING = "stopping"


@dataclass
class ErrorRecord:
    t_ns: int
    source_id: str
    level: str          # "info" | "warning" | "error"
    code: str
    message: str
    hint: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class ErrorLog:
    """Thread-safe bounded log of timestamped, source-tagged records."""

    def __init__(self, capacity: int = 5000) -> None:
        self._items: Deque[ErrorRecord] = collections.deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._seq = 0
        self._listeners: List = []

    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn) -> None:
        if fn in self._listeners:
            self._listeners.remove(fn)

    def record(self, rec: ErrorRecord) -> None:
        with self._lock:
            self._items.append(rec)
            self._seq += 1
        for fn in list(self._listeners):
            try:
                fn(rec)
            except Exception:  # a broken listener must never break acquisition
                pass

    @property
    def seq(self) -> int:
        return self._seq

    def snapshot(self) -> List[ErrorRecord]:
        with self._lock:
            return list(self._items)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


@dataclass
class HealthSnapshot:
    source_id: str
    state: SourceState
    state_since_ns: int
    last_data_ns: Optional[int]
    samples_total: int
    lines_total: int
    bytes_total: int
    rate_hz: float                 # measured sample (or line) rate over the last window
    nominal_rate_hz: float
    dropped_exact: int             # known-exact drops (queue overflow, sample counter gaps)
    dropped_estimated: int         # inferred from timing; location uncertain
    reconnects: int
    error_count: int
    last_error: str
    queue_fill: float              # 0..1
    notes: Dict[str, str] = field(default_factory=dict)


class SourceHealth:
    """Mutable, lock-protected health counters for one source."""

    def __init__(self, source_id: str, nominal_rate_hz: float = 0.0) -> None:
        self.source_id = source_id
        self._lock = threading.Lock()
        self.state = SourceState.IDLE
        self.state_since_ns = 0
        self.last_data_ns: Optional[int] = None
        self.samples_total = 0
        self.lines_total = 0
        self.bytes_total = 0
        self.nominal_rate_hz = nominal_rate_hz
        self.dropped_exact = 0
        self.dropped_estimated = 0
        self.reconnects = 0
        self.error_count = 0
        self.last_error = ""
        self.queue_fill = 0.0
        self.notes: Dict[str, str] = {}
        self._rate_win: Deque[tuple] = collections.deque(maxlen=256)

    def set_state(self, state: SourceState, now_ns: int) -> bool:
        with self._lock:
            changed = state != self.state
            if changed:
                self.state = state
                self.state_since_ns = now_ns
            return changed

    def on_samples(self, n: int, nbytes: int, now_ns: int) -> None:
        with self._lock:
            self.samples_total += n
            self.bytes_total += nbytes
            self.last_data_ns = now_ns
            self._rate_win.append((now_ns, self.samples_total))

    def on_lines(self, n: int, nbytes: int, now_ns: int) -> None:
        with self._lock:
            self.lines_total += n
            self.bytes_total += nbytes
            self.last_data_ns = now_ns
            self._rate_win.append((now_ns, self.lines_total))

    def touch(self, now_ns: int) -> None:
        """Liveness without payload (e.g. UART bytes that did not complete a line)."""
        with self._lock:
            self.last_data_ns = now_ns

    def add_dropped(self, n: int, exact: bool) -> None:
        with self._lock:
            if exact:
                self.dropped_exact += int(n)
            else:
                self.dropped_estimated += int(n)

    def on_error(self, message: str) -> None:
        with self._lock:
            self.error_count += 1
            self.last_error = message

    def on_reconnect(self) -> None:
        with self._lock:
            self.reconnects += 1

    def set_note(self, key: str, value: str) -> None:
        with self._lock:
            if value:
                self.notes[key] = value
            else:
                self.notes.pop(key, None)

    def reset_counters(self) -> None:
        with self._lock:
            self.samples_total = self.lines_total = self.bytes_total = 0
            self.dropped_exact = self.dropped_estimated = 0
            self._rate_win.clear()
            self.last_data_ns = None

    def snapshot(self, now_ns: int, window_ns: int = 2_000_000_000) -> HealthSnapshot:
        with self._lock:
            rate = 0.0
            if len(self._rate_win) >= 2:
                newest_t, newest_c = self._rate_win[-1]
                base_t, base_c = self._rate_win[0]
                for t, c in self._rate_win:
                    if newest_t - t <= window_ns:
                        base_t, base_c = t, c
                        break
                if newest_t > base_t and now_ns - newest_t < 3 * window_ns:
                    rate = (newest_c - base_c) * 1e9 / (newest_t - base_t)
            return HealthSnapshot(
                source_id=self.source_id,
                state=self.state,
                state_since_ns=self.state_since_ns,
                last_data_ns=self.last_data_ns,
                samples_total=self.samples_total,
                lines_total=self.lines_total,
                bytes_total=self.bytes_total,
                rate_hz=rate,
                nominal_rate_hz=self.nominal_rate_hz,
                dropped_exact=self.dropped_exact,
                dropped_estimated=self.dropped_estimated,
                reconnects=self.reconnects,
                error_count=self.error_count,
                last_error=self.last_error,
                queue_fill=self.queue_fill,
                notes=dict(self.notes),
            )
