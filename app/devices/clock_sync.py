"""Device sample clock -> session timebase.

A PPK2 delivers samples at a hardware-timed rate, but they reach the host in
USB-sized bursts with variable latency.  Timestamping each chunk with its
arrival time would put ~1-16 ms of jitter on every sample.  Instead we model

    t(i) = offset + i * dt            (i = sample index within the run)

and estimate ``offset`` as the *lower envelope* of ``arrival - end_index * dt``:
latency is never negative, so the smallest observed value is the best estimate of
the true offset.  The estimate is allowed to creep upward slowly (``creep_ppm``)
so a device clock that is slightly slower than nominal does not look like a
permanent latency; it snaps down immediately when a lower value is seen.

Loss that the stream cannot report itself (no sequence information) shows up as
a *persistent* rise of the lag: chunks keep arriving later than the model by
roughly the amount of missing data, instead of recovering as a stall would.  When
the lag stays above ``loss_threshold_ns`` for ``loss_window_ns`` the mapper reports
an *estimated* loss and re-bases.  The position of such a loss is only known to
within the detection window, so callers record it as an uncertain interval.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional, Tuple


@dataclass
class LossEstimate:
    missing_samples: int
    t_window_start_ns: int      # start of the interval in which the loss happened
    t_window_end_ns: int


class ClockMapper:
    def __init__(self, rate_hz: float, creep_ppm: float = 150.0,
                 loss_threshold_ns: int = 50_000_000, loss_window_ns: int = 3_000_000_000,
                 warmup_ns: int = 4_000_000_000) -> None:
        self.rate_hz = float(rate_hz)
        self.dt = 1e9 / self.rate_hz
        self.creep = creep_ppm * 1e-6
        self.loss_threshold_ns = loss_threshold_ns
        self.loss_window_ns = loss_window_ns
        # Right after start_measuring a PPK2 host reads slower than the device produces: a backlog of up to
        # ~300 ms builds in the USB/serial driver and drains over ~2 s.  That is recoverable latency, not
        # loss, so no loss is declared during warm-up.
        self.warmup_ns = warmup_ns
        self.reset()

    def reset(self) -> None:
        self.offset: Optional[float] = None
        self._first_arrival: Optional[int] = None
        self._last_arrival: Optional[int] = None
        self._lags: Deque[Tuple[int, float]] = deque()

    def update(self, arrival_ns: int, start_idx: int, n: int) -> Tuple[int, Optional[LossEstimate]]:
        """Process a chunk of ``n`` samples starting at run-relative ``start_idx``.

        Returns the time of the chunk's first sample and an optional loss estimate.
        """
        end_idx = start_idx + n
        cand = arrival_ns - end_idx * self.dt
        if self._first_arrival is None:
            self._first_arrival = arrival_ns
        if self.offset is None:
            self.offset = cand
        else:
            if self._last_arrival is not None and arrival_ns > self._last_arrival:
                self.offset += self.creep * (arrival_ns - self._last_arrival)
            if cand < self.offset:
                self.offset = cand
        self._last_arrival = arrival_ns
        lag = cand - self.offset

        loss = None
        if arrival_ns - self._first_arrival < self.warmup_ns:
            self._lags.clear()            # warm-up: lag is start-up backlog, never loss
        else:
            self._lags.append((arrival_ns, lag))
        while self._lags and arrival_ns - self._lags[0][0] > self.loss_window_ns:
            self._lags.popleft()
        if (len(self._lags) >= 4 and arrival_ns - self._lags[0][0] >= 0.8 * self.loss_window_ns
                and min(l for _, l in self._lags) > self.loss_threshold_ns):
            persistent = min(l for _, l in self._lags)
            window_start = self._lags[0][0]
            self.offset += persistent
            missing = int(round(persistent / self.dt))
            loss = LossEstimate(missing, int(window_start), int(arrival_ns))
            self._lags.clear()
        t_first = self.offset + start_idx * self.dt
        return int(round(t_first)), loss

    def skip(self, n: int) -> None:
        """Account for ``n`` samples inserted by the caller (exact drops) - nothing to do:
        the index space already includes them, so the model stays consistent."""
        return None
