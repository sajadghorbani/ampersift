"""Session timebase.

Every timestamp in the application is an integer number of nanoseconds on the
``time.perf_counter_ns()`` timeline, expressed relative to the start of the
session ("session time").  A single :class:`SessionClock` instance is shared by
every acquisition worker so power samples, UART lines and events from all
devices are directly comparable.

``perf_counter_ns`` is monotonic and unaffected by wall-clock adjustments; the
wall-clock anchor captured at construction is stored only as metadata.
"""
from __future__ import annotations

import math
import time


class SessionClock:
    __slots__ = ("t0_perf_ns", "t0_wall_ns")

    def __init__(self, t0_perf_ns: int | None = None, t0_wall_ns: int | None = None) -> None:
        # Capture both anchors back-to-back so their skew is a few hundred ns.
        self.t0_perf_ns = time.perf_counter_ns() if t0_perf_ns is None else int(t0_perf_ns)
        self.t0_wall_ns = time.time_ns() if t0_wall_ns is None else int(t0_wall_ns)

    def now(self) -> int:
        """Session time in ns."""
        return time.perf_counter_ns() - self.t0_perf_ns

    def from_perf(self, perf_ns: int) -> int:
        return int(perf_ns) - self.t0_perf_ns

    def to_wall_ns(self, session_ns: int) -> int:
        return self.t0_wall_ns + int(session_ns)

    def reset(self) -> None:
        self.t0_perf_ns = time.perf_counter_ns()
        self.t0_wall_ns = time.time_ns()


NS = 1_000_000_000


def wall_text(wall_s: float, fmt: str = "%H:%M:%S", digits: int = 3) -> str:
    """Local wall-clock text of ``wall_s`` (seconds since the epoch) as ``fmt`` plus ``.`` and ``digits`` decimals (truncated, so the
    fraction never carries into the seconds). Empty text when the time cannot be converted: NaN, infinite, or outside the range the C
    library accepts (on Windows ``localtime`` fails below 0)."""
    try:
        if not math.isfinite(wall_s):
            return ""
        sec = math.floor(wall_s)
        text = time.strftime(fmt, time.localtime(sec))
    except (OSError, OverflowError, ValueError):
        return ""
    if digits > 0:
        text += "." + f"{int((wall_s - sec) * 10 ** digits):0{digits}d}"
    return text


def s_to_ns(seconds: float) -> int:
    return int(round(seconds * NS))


def ns_to_s(ns: int | float) -> float:
    return ns / NS
