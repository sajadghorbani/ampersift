"""Shared machinery of the segment displays (7- and 14-segment): sample each segment of each character cell, match the pattern of lit
segments against a table of characters.

A region holds ``cells`` characters side by side. A character cell is laid out in unit coordinates (``u`` across, ``v`` down, 0..1); a
segment is a line in them, sampled at a few points. The body of the character is the cell inset by ``pad_x`` / ``pad_y``, and an
italic display is sheared by ``slant`` degrees. A point's score is the share of foreground pixels around it (the foreground comes from
the pipeline's adaptive threshold), the segment's score the mean over its points: about 1 for a lit segment, about 0 for an unlit one.
"""
from __future__ import annotations

import math
from typing import Dict, List, Sequence, Tuple

import numpy as np

from .. import imageops
from .base import Shape

Line = Tuple[Tuple[float, float], Tuple[float, float]]
DP_LEVEL = 0.2                                           # a decimal point is lit when this share of the (wide) window around it is foreground


class SegmentReader:
    """Sample points of the segments of every cell of a ``w x h`` region."""

    def __init__(self, layout: Dict[str, Line], cells: int, slant: float = 0.0, pad_x: float = 0.08, pad_y: float = 0.05, points: int = 5) -> None:
        self.names = list(layout)
        self.layout = layout
        self.cells = cells
        self.slant, self.pad_x, self.pad_y, self.points = slant, pad_x, pad_y, max(2, points)
        self._cache: Tuple[Tuple[int, int], np.ndarray, int] = ((0, 0), np.zeros(0), 1)

    def cell_point(self, cell: int, u: float, v: float, w: int, h: int) -> Tuple[float, float]:
        """Pixel position of the unit-cell point ``(u, v)`` (the body of the character, sheared) of cell number ``cell``."""
        cw = w / self.cells
        shear = math.tan(math.radians(self.slant)) * (h * (1 - 2 * self.pad_y)) / max(cw * (1 - 2 * self.pad_x), 1.0)
        uu = u + shear * (0.5 - v)
        x = cell * cw + (self.pad_x + uu * (1 - 2 * self.pad_x)) * cw
        y = (self.pad_y + v * (1 - 2 * self.pad_y)) * h
        return x, y

    def sample_points(self, w: int, h: int) -> Tuple[np.ndarray, int]:
        """``(points, radius)``: pixel coordinates ``(cells, segments, n, 2)`` and the radius (pixels) of the window a point looks at."""
        if self._cache[0] == (w, h):
            return self._cache[1], self._cache[2]
        pts = np.zeros((self.cells, len(self.names), self.points, 2), dtype=np.float32)
        ts = np.linspace(0.2, 0.8, self.points)                           # (the middle of the segment: its pointed ends are thinner than the window)
        for c in range(self.cells):
            for s, name in enumerate(self.names):
                (u0, v0), (u1, v1) = self.layout[name]
                for k, t in enumerate(ts):
                    pts[c, s, k] = self.cell_point(c, u0 + (u1 - u0) * t, v0 + (v1 - v0) * t, w, h)
        cw = w / self.cells
        r = max(1, int(round(0.03 * min(cw, h))))
        self._cache = ((w, h), pts, r)
        return pts, r

    def scores(self, active: np.ndarray) -> np.ndarray:
        """``(cells, segments)`` scores in 0..1 from the foreground mask of the region."""
        h, w = active.shape
        pts, r = self.sample_points(w, h)
        act = active.astype(np.float32)
        cover = imageops.box_blur(act, r)
        xi = np.clip(np.round(pts[..., 0]).astype(int), 0, w - 1)
        yi = np.clip(np.round(pts[..., 1]).astype(int), 0, h - 1)
        out = cover[yi, xi].mean(axis=2)
        if "dp" in self.names:                                              # a decimal point is a dot: look wider, in and around where it should be
            k = self.names.index("dp")
            wide = imageops.box_blur(act, 2 * r + 1)
            best = np.zeros(out.shape[0], np.float32)
            for dx, dy in ((0, 0), (-r - 1, 0), (r + 1, 0), (0, -r - 1), (0, r + 1)):
                best = np.maximum(best, wide[np.clip(yi[:, k, 0] + dy, 0, h - 1), np.clip(xi[:, k, 0] + dx, 0, w - 1)])
            out[:, k] = best
        return out

    def shapes(self, w: int, h: int, scores: np.ndarray, lit_level: float) -> List[Shape]:
        pts, _r = self.sample_points(w, h)
        out: List[Shape] = []
        for c in range(self.cells):
            for s in range(len(self.names)):
                lit = scores[c, s] >= lit_level
                color = "#35d07f" if lit else "#ff5d73"
                for x, y in pts[c, s]:
                    out.append(Shape("point", (float(x), float(y)), color))
        return out


def pattern_vectors(table: Dict[str, Sequence[str]], names: Sequence[str]) -> Tuple[List[str], np.ndarray]:
    """``(characters, patterns)``: for every character (a table entry may list several variants) the 0 / 1 vector over the segment names."""
    chars: List[str] = []
    rows: List[np.ndarray] = []
    for ch, variants in table.items():
        for pattern in (variants if isinstance(variants, (list, tuple)) else [variants]):
            chars.append(ch)
            rows.append(np.array([1.0 if n in pattern else 0.0 for n in names]))
    return chars, np.array(rows)


def match_cell(scores: np.ndarray, chars: Sequence[str], patterns: np.ndarray, prefer: str = "") -> Tuple[str, float, float]:
    """``(character, cost, second cost)``: the table entry nearest to the segment scores (sum of absolute differences; among equal costs
    the characters in ``prefer`` win, so a digit beats a look-alike letter). The second cost is the best one of a *different* character."""
    cost = np.abs(patterns - scores[None, :]).sum(axis=1)
    order = np.argsort(cost, kind="stable")
    best = int(order[0])
    for i in order:                                                        # ties: prefer the wanted characters
        if cost[i] - cost[best] > 1e-9:
            break
        if chars[i] in prefer and chars[best] not in prefer:
            best = int(i)
    second = next((float(cost[i]) for i in order if chars[i] != chars[best]), float(cost[best]) + 1.0)
    return chars[best], float(cost[best]), second


def clarity(scores: np.ndarray) -> float:
    """How clearly the segments are lit or unlit: 1 when every score is 0 or 1, 0 when they are all 0.5."""
    return float(np.mean(np.abs(2.0 * np.asarray(scores) - 1.0)))
