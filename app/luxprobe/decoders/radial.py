"""Radial scanning shared by the analog decoders (dials, gauges, clocks): look along rays from a centre for the needle or the hands.

Angles are in degrees, clockwise from straight up (12 o'clock), the way a dial is read; ``direction`` turns one into a pixel step
(``x`` to the right, ``y`` down).
"""
from __future__ import annotations

import math
from typing import List, Tuple

import numpy as np

from .. import imageops


def direction(angle_deg) -> Tuple[np.ndarray, np.ndarray]:
    a = np.radians(np.asarray(angle_deg, dtype=np.float64))
    return np.sin(a), -np.cos(a)


def needle_image(signal: np.ndarray, fraction: float = 0.3, floor: float = 30.0) -> np.ndarray:
    """The signal image (foreground positive) scaled so that 1 is the foreground's strength (its 99th percentile, but at least ``floor`` grey levels:
    noise alone is not a needle) and cut at 0; a thin needle or hand, whose pixels the threshold of the pipeline would half lose, still reaches
    ``fraction`` of it."""
    s = np.clip(np.asarray(signal, dtype=np.float32), 0.0, None)
    ref = float(np.percentile(s, 99.0)) if s.size else 0.0
    return s / max(ref, floor)


def polar_samples(img: np.ndarray, cx: float, cy: float, radii: np.ndarray, angles: np.ndarray) -> np.ndarray:
    """``(len(angles), len(radii))`` values of ``img`` along the rays from ``(cx, cy)`` (bilinear)."""
    dx, dy = direction(angles)
    x = cx + dx[:, None] * radii[None, :]
    y = cy + dy[:, None] * radii[None, :]
    return imageops.sample_bilinear(img, x, y)


def run_lengths(on: np.ndarray, gap: int = 2) -> np.ndarray:
    """For every ray (row) the number of samples it stays on, counted from the start, a gap of up to ``gap`` samples allowed."""
    n_a, n_r = on.shape
    alive = np.ones(n_a, bool)
    misses = np.zeros(n_a, int)
    length = np.zeros(n_a, int)
    for k in range(n_r):
        ok = on[:, k]
        misses = np.where(ok, 0, misses + 1)
        alive &= misses <= gap
        length = np.where(alive & ok, k + 1, length)
    return length


def plateau(values: np.ndarray, index: int, fraction: float = 0.85) -> Tuple[int, int]:
    """``(first, last)`` index of the stretch around ``index`` where the values stay at least ``fraction`` of the one at ``index``."""
    level = values[index] * fraction
    lo = index
    while lo > 0 and values[lo - 1] >= level:
        lo -= 1
    hi = index
    while hi < len(values) - 1 and values[hi + 1] >= level:
        hi += 1
    return lo, hi


def centroid_angle(angles: np.ndarray, values: np.ndarray, lo: int, hi: int) -> float:
    w = values[lo:hi + 1].astype(np.float64)
    if w.sum() <= 0:
        return float(angles[(lo + hi) // 2])
    return float((angles[lo:hi + 1] * w).sum() / w.sum())


def find_hands(angles: np.ndarray, length: np.ndarray, floor: float, separation_deg: float = 6.0, wrap: bool = True) -> List[Tuple[float, float, float]]:
    """The hands in a profile of lengths over angles: ``[(angle, length, width in degrees)]`` for every stretch above ``floor`` (the
    centre of the stretch weighted by length, its peak length, its width where it is above half its peak), longest first. With ``wrap``
    the profile is circular (a hand across 0 degrees is one hand)."""
    n = len(length)
    above = length > floor
    if not above.any():
        return []
    step = float(angles[1] - angles[0]) if n > 1 else 1.0
    start = 0
    if wrap and above[0] and above[-1]:                                    # begin at a gap so that no stretch is cut in two
        gaps = np.flatnonzero(~above)
        if len(gaps):
            start = int(gaps[0])
    order = [(start + i) % n for i in range(n)] if wrap else list(range(n))
    groups: List[List[int]] = []
    cur: List[int] = []
    for i in order:
        if above[i]:
            cur.append(i)
        elif cur:
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    hands = []
    for g in groups:
        ln = length[g].astype(np.float64)
        peak = float(ln.max())
        ang = np.array([angles[i] for i in g], dtype=np.float64)
        if wrap:
            ang = np.unwrap(np.radians(ang)) * 180.0 / math.pi
        core = ln >= 0.85 * peak
        centre = float((ang[core] * ln[core]).sum() / ln[core].sum()) % 360.0 if wrap else float((ang[core] * ln[core]).sum() / ln[core].sum())
        width = float(np.count_nonzero(ln >= 0.5 * peak)) * step
        hands.append((centre, peak, width))
    merged: List[Tuple[float, float, float]] = []
    for h in sorted(hands, key=lambda t: -t[1]):                          # two stretches closer than the separation are one hand
        if all(abs((h[0] - m[0] + 180.0) % 360.0 - 180.0) >= separation_deg for m in merged):
            merged.append(h)
    return merged
