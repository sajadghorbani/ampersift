"""LogHub: single consumer that merges every UART worker's lines in time order.

Workers timestamp lines independently (on the shared clock) and ``submit`` them
without blocking.  The hub holds each line for a short reorder window, releases
them sorted by time into the :class:`LogStore`, evaluates pattern rules and
forwards to listeners (the recorder).  This keeps the store's time column sorted -
which makes binary search for "nearest log line" exact - without any worker ever
waiting on another.
"""
from __future__ import annotations

import heapq
import queue
import threading
import time
from typing import Callable, List, Optional, Tuple

from ..analysis.rules import RuleEngine
from ..core.clock import SessionClock
from ..core.errors import ErrorLog, ErrorRecord
from ..core.events import EventStore
from ..storage.log_store import LogStore

REORDER_NS = 25_000_000


class LogHub:
    def __init__(self, store: LogStore, events: EventStore, clock: SessionClock,
                 errors: Optional[ErrorLog] = None, rules: Optional[RuleEngine] = None,
                 max_queue: int = 200_000, reorder_ns: int = REORDER_NS) -> None:
        self.store = store
        self.events = events
        self.clock = clock
        self.errors = errors
        self.rules = rules or RuleEngine()
        self.reorder_ns = reorder_ns
        self._q: "queue.Queue[tuple]" = queue.Queue(maxsize=max_queue)
        self._heap: List[Tuple[int, int, str, str, int]] = []
        self._seq = 0
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.dropped = 0
        self.failed = 0
        self.listeners: List[Callable[[int, str, str, int], None]] = []
        self._warned = False

    # -- producers -----------------------------------------------------------
    def submit(self, t_ns: int, source_id: str, text: str, flags: int = 0) -> bool:
        try:
            self._q.put_nowait((t_ns, source_id, text, flags))
            return True
        except queue.Full:
            self.dropped += 1
            if not self._warned and self.errors is not None:
                self._warned = True
                self.errors.record(ErrorRecord(self.clock.now(), source_id, "error", "log_overflow",
                                               "Log queue overflow - lines are being dropped",
                                               "The consumer cannot keep up; reduce UART traffic or close busy panels."))
            return False

    # -- lifecycle -------------------------------------------------------------
    def _report_failure(self, source_id: str, exc: Exception) -> None:
        self.failed = getattr(self, "failed", 0) + 1
        if self.failed == 1 and self.errors is not None:
            try:
                self.errors.record(ErrorRecord(self.clock.now(), source_id, "error", "log_store_failed",
                                               f"Storing or evaluating a log line failed: {exc!r}",
                                               "Log lines may be missing from the store; the log hub keeps running."))
            except Exception:
                pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="log-hub", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def flush(self, timeout: float = 2.0) -> None:
        """Block until everything submitted so far has reached the store (tests, shutdown)."""
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            if self._q.empty() and not self._heap:
                return
            time.sleep(0.005)

    # -- consumer ----------------------------------------------------------------
    def _release(self, upto_ns: Optional[int]) -> None:
        while self._heap and (upto_ns is None or self._heap[0][0] <= upto_ns):
            t, _, source_id, text, flags = heapq.heappop(self._heap)
            try:
                self.store.append(t, source_id, text, flags)
                if not (flags & 8):                           # not an app notice
                    for ev in self.rules.apply(source_id, text, t):
                        self.events.add(ev)
            except Exception as exc:                          # one bad line / rule must not kill the only consumer thread
                self._report_failure(source_id, exc)
            for fn in self.listeners:
                try:
                    fn(t, source_id, text, flags)
                except Exception:
                    pass

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.01)
                self._seq += 1
                heapq.heappush(self._heap, (item[0], self._seq, item[1], item[2], item[3]))
                # drain what is immediately available
                for _ in range(10_000):
                    try:
                        item = self._q.get_nowait()
                    except queue.Empty:
                        break
                    self._seq += 1
                    heapq.heappush(self._heap, (item[0], self._seq, item[1], item[2], item[3]))
            except queue.Empty:
                pass
            self._release(self.clock.now() - self.reorder_ns)
        # final drain
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            self._seq += 1
            heapq.heappush(self._heap, (item[0], self._seq, item[1], item[2], item[3]))
        self._release(None)
