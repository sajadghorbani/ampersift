"""Frame accumulation of LuxProbe: a multiplexed display shows only some of its digits in any one camera frame, a camera sees a scanned
display as a beat of bright and dark, a reflection moves from one frame to the next. Holding the brightest (lit segments) or the darkest
(dark ink) of the last fraction of a second puts the whole picture back; the mean smooths noise.

``Accumulator`` keeps the last ``window_s`` seconds of one region; ``estimate_period`` finds the period of the flicker in a brightness
history so that the ``auto`` mode can stretch the window over one whole beat; ``PolarityTracker`` decides whether a region's foreground
is lit (bright) or ink (dark) and keeps that decision steady.
"""
from __future__ import annotations

from collections import deque
from typing import Deque, Optional, Tuple

import numpy as np

from . import imageops

MAX_FRAMES = 64                                          # most frames one region keeps
MAX_WINDOW_S = 2.5                                       # longest the auto mode stretches a window over a flicker period
FLICKER_DEPTH = 0.12                                     # share of the brightness a flicker must modulate to be a flicker


class Accumulator:
    """The last frames of one region (their colour and grey patches) with the time of each."""

    def __init__(self, max_frames: int = MAX_FRAMES) -> None:
        self.max_frames = max_frames
        self._buf: Deque[Tuple[float, np.ndarray, np.ndarray]] = deque()
        self._peak: Optional[np.ndarray] = None
        self._peak_t = 0.0

    def reset(self) -> None:
        self._buf.clear()
        self._peak = None

    def __len__(self) -> int:
        return len(self._buf)

    def push(self, t_s: float, rgb: np.ndarray, gray: np.ndarray) -> None:
        if self._buf and self._buf[-1][2].shape != gray.shape:                  # (the region was resized: start again)
            self.reset()
        self._buf.append((t_s, rgb, gray))
        while len(self._buf) > self.max_frames:
            self._buf.popleft()

    def trim(self, window_s: float) -> None:
        """Drop the frames older than ``window_s`` before the newest (the newest is always kept)."""
        if not self._buf:
            return
        t_new = self._buf[-1][0]
        while len(self._buf) > 1 and t_new - self._buf[0][0] > window_s:
            self._buf.popleft()

    def result(self, mode: str, window_s: float = 0.3, dark: bool = False) -> Tuple[np.ndarray, np.ndarray]:
        """``(grey, colour)`` of the accumulated frames. ``max`` / ``min`` hold the brightest / darkest value of every pixel, ``mean``
        averages, ``decay`` is a held peak (a held minimum with ``dark``) that fades over about ``window_s``, ``none`` is the newest frame.
        The colour is always the mean."""
        t, rgb, gray = self._buf[-1]
        if mode == "none" or len(self._buf) == 1 and mode != "decay":
            return gray, rgb
        grays = np.stack([b[2] for b in self._buf])
        if mode == "max":
            g = grays.max(axis=0)
        elif mode == "min":
            g = grays.min(axis=0)
        elif mode == "mean":
            g = grays.mean(axis=0)
        elif mode == "decay":
            x = 255.0 - gray if dark else gray                                 # (the dark ink is held as a peak of the inverted picture)
            if self._peak is None or self._peak.shape != gray.shape:
                self._peak, self._peak_t = x.copy(), t
            k = 0.5 ** (max(t - self._peak_t, 0.0) / max(window_s / 2.0, 1e-3))
            self._peak = np.maximum(x, self._peak * k)
            self._peak_t = t
            g = 255.0 - self._peak if dark else self._peak
        else:
            g = gray
        colour = np.stack([b[1] for b in self._buf]).mean(axis=0).astype(np.uint8) if len(self._buf) > 1 else rgb
        return g.astype(np.float32), colour


def estimate_period(t: np.ndarray, level: np.ndarray, min_depth: float = FLICKER_DEPTH) -> Optional[float]:
    """The period (seconds) of the flicker of a brightness history, None when it does not flicker or no period is clear.

    The series is put on an even time grid, its autocorrelation is taken, and the first clear peak after the first dip is the period. The
    history must span at least two periods; ``min_depth`` is the share of the mean brightness the flicker must swing by."""
    t = np.asarray(t, dtype=np.float64)
    y = np.asarray(level, dtype=np.float64)
    if len(t) < 12 or t[-1] - t[0] < 0.5:
        return None
    mean = float(y.mean())
    if mean <= 1e-6 or (np.percentile(y, 95) - np.percentile(y, 5)) < min_depth * mean:
        return None
    dt = float(np.median(np.diff(t)))
    if dt <= 0:
        return None
    grid = np.arange(t[0], t[-1], dt)
    z = np.interp(grid, t, y)
    z = z - z.mean()
    n = len(z)
    f = np.fft.rfft(z, 2 * n)
    acf = np.fft.irfft(f * np.conj(f))[:n]
    if acf[0] <= 1e-12:
        return None
    acf = acf / acf[0]
    lo = 2
    hi = n // 2
    if hi <= lo + 1:
        return None
    dip = lo
    while dip < hi and acf[dip] > 0.0:                                                 # leave the main lobe at lag 0
        dip += 1
    if dip >= hi:
        return None
    k = dip + int(np.argmax(acf[dip:hi]))
    if acf[k] < 0.3 or k <= 1:
        return None
    return float(k * dt)


class PolarityTracker:
    """Whether the foreground of a region is brighter (``bright``) or darker (``dark``) than its background, from the skew of its grey
    values, smoothed over time with a margin so that a blank or noisy region keeps the last decision."""

    def __init__(self, default: str = "bright") -> None:
        self.state = default if default in ("bright", "dark") else "bright"
        self._ema = 0.0
        self._seen = False

    def update(self, gray: np.ndarray) -> str:
        if gray.size < 16:
            return self.state
        if gray.size > 4000:
            gray = gray[::2, ::2]
        if float(gray.std()) < 4.0:
            return self.state
        s = imageops.skew_sign(gray)
        if not self._seen:
            self._ema, self._seen = s, abs(s) > 0.3
        else:
            self._ema = 0.85 * self._ema + 0.15 * s
        if self._ema > 0.25:
            self.state = "bright"
        elif self._ema < -0.25:
            self.state = "dark"
        return self.state
