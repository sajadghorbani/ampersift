"""Eye mask test: does the eye keep out of a region it must not enter?

A *mask* is a set of keep-out polygons in the coordinates of one unit interval - ``u`` from 0 to 1 across the bit (the middle of the eye is
0.5, the crossings are at 0 and 1; the display of 2 UI that starts in the middle of an eye is taken care of) and ``level`` from 0 at the low rail to 1 at the high rail (so a mask does not depend on the volts of the
signal) - and optionally a ``top`` and a ``bottom`` limit: levels above or below them are violations (overshoot, undershoot). The polygons
repeat in every eye of the display. The test counts the share of the folded samples that fall inside the mask - the *hit ratio* - and passes
when it is not above what is ``allowed`` (0: not one sample). The *margin* says how much the polygons could grow (positive) or have to
shrink (negative) about their centre before that changes: the usual "mask margin" of an eye test, in percent.

Pure NumPy: the Eye Diagram card (``ui/panels/eye.py``) and the scripting module (``scripting/eyes.py``) both use it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import numpy as np

from .eye import EyeAccumulator, EyeError

Point = Tuple[float, float]
MAX_SCALE = 4.0                      # the margin search stops at a mask this many times the size (a margin of +300 % or more is reported as 300)
SEARCH_STEPS = 24
DEFAULT_LIMITS = (-0.30, 1.30)       # bottom, top of the presets: one third of the amplitude beyond a rail


@dataclass(frozen=True)
class EyeMask:
    """Keep-out ``polygons`` (lists of ``(u, level)``) within one unit interval, with optional ``bottom`` / ``top`` levels; ``centre`` is the point
    the polygons grow about when the mask is scaled."""
    name: str
    polygons: Tuple[Tuple[Point, ...], ...] = ()
    bottom: Optional[float] = None
    top: Optional[float] = None
    centre: Point = (0.5, 0.5)

    def scaled(self, factor: float) -> "EyeMask":
        cx, cy = self.centre
        polys = tuple(tuple((cx + (u - cx) * factor, cy + (v - cy) * factor) for u, v in poly) for poly in self.polygons)
        return EyeMask(self.name, polys, self.bottom, self.top, self.centre)

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "polygons": [[list(p) for p in poly] for poly in self.polygons], "bottom": self.bottom, "top": self.top}

    def problems(self) -> List[str]:
        out = []
        for i, poly in enumerate(self.polygons):
            if len(poly) < 3:
                out.append(f"polygon {i + 1} has {len(poly)} point(s); it needs at least 3")
        if not self.polygons and self.bottom is None and self.top is None:
            out.append("the mask has no polygon and no top / bottom limit: there is nothing to test")
        if self.bottom is not None and self.top is not None and self.bottom >= self.top:
            out.append(f"the bottom limit ({self.bottom:g}) must be below the top limit ({self.top:g})")
        return out


def hexagon(x1: float = 0.30, x2: float = 0.15, height: float = 0.60, bottom: Optional[float] = DEFAULT_LIMITS[0],
            top: Optional[float] = DEFAULT_LIMITS[1]) -> EyeMask:
    """The classic six-sided mask: its left and right tips ``x1`` unit intervals from the middle of the eye (at the middle level), its flat top and
    bottom ``x2`` either side of the middle and ``height`` (of the amplitude) apart."""
    h = height / 2.0
    pts = ((0.5 - x1, 0.5), (0.5 - x2, 0.5 + h), (0.5 + x2, 0.5 + h), (0.5 + x1, 0.5), (0.5 + x2, 0.5 - h), (0.5 - x2, 0.5 - h))
    return EyeMask("hexagon", (pts,), bottom, top)


def diamond(width: float = 0.60, height: float = 0.60, bottom: Optional[float] = DEFAULT_LIMITS[0], top: Optional[float] = DEFAULT_LIMITS[1]) -> EyeMask:
    """A diamond ``width`` unit intervals wide and ``height`` (of the amplitude) high, in the middle of the eye."""
    w, h = width / 2.0, height / 2.0
    return EyeMask("diamond", (((0.5 - w, 0.5), (0.5, 0.5 + h), (0.5 + w, 0.5), (0.5, 0.5 - h)),), bottom, top)


def rectangle(width: float = 0.50, height: float = 0.60, bottom: Optional[float] = DEFAULT_LIMITS[0], top: Optional[float] = DEFAULT_LIMITS[1]) -> EyeMask:
    """A rectangle ``width`` unit intervals wide and ``height`` (of the amplitude) high: the opening the eye must have."""
    w, h = width / 2.0, height / 2.0
    return EyeMask("rectangle", (((0.5 - w, 0.5 - h), (0.5 + w, 0.5 - h), (0.5 + w, 0.5 + h), (0.5 - w, 0.5 + h)),), bottom, top)


PRESETS = {"hexagon": hexagon, "diamond": diamond, "rectangle": rectangle}


def make(mask: Union[str, "EyeMask", Dict[str, Any], Sequence[Sequence[Point]]], scale: float = 1.0, **shape: Any) -> EyeMask:
    """A mask from what a user gives: a preset name (``"hexagon"``, ``"diamond"``, ``"rectangle"``; ``shape`` are its parameters - ``x1``, ``x2``,
    ``height``, ``width``, ``top``, ``bottom``), an ``EyeMask``, a dict ``{"polygons": [[(u, level), ...], ...], "top": ..., "bottom": ...}`` or a
    list of polygons. ``scale`` grows or shrinks the polygons about the middle of the eye. ``ValueError`` says what is wrong."""
    if isinstance(mask, EyeMask):
        m = mask
    elif isinstance(mask, str):
        key = mask.strip().lower()
        if key not in PRESETS:
            raise ValueError(f"unknown eye mask {mask!r}; the presets are {', '.join(PRESETS)} (or give polygons)")
        try:
            m = PRESETS[key](**shape)
        except TypeError as exc:
            raise ValueError(f"the {key} mask does not take {exc}") from None
    elif isinstance(mask, dict):
        m = EyeMask(str(mask.get("name", "custom")), _polygons(mask.get("polygons", ())), mask.get("bottom"), mask.get("top"))
    else:
        m = EyeMask("custom", _polygons(mask), shape.get("bottom"), shape.get("top"))
    if not float(scale) > 0:
        raise ValueError("the scale of a mask is a number above 0")
    problems = m.problems()
    if problems:
        raise ValueError("the eye mask cannot work: " + "; ".join(problems))
    return m if scale == 1.0 else m.scaled(float(scale))


def _polygons(polys: Iterable[Iterable[Sequence[float]]]) -> Tuple[Tuple[Point, ...], ...]:
    out = []
    for poly in polys:
        pts = []
        for p in poly:
            if len(p) != 2:
                raise ValueError(f"a mask point is (u, level), not {tuple(p)!r}")
            pts.append((float(p[0]), float(p[1])))
        out.append(tuple(pts))
    return tuple(out)


def inside(poly: Sequence[Point], u: np.ndarray, level: np.ndarray) -> np.ndarray:
    """Whether each point ``(u, level)`` (broadcast against each other) is inside the polygon (even-odd rule)."""
    u, level = np.broadcast_arrays(np.asarray(u, dtype=np.float64), np.asarray(level, dtype=np.float64))
    hit = np.zeros(u.shape, dtype=bool)
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        crosses = (y1 > level) != (y2 > level)
        dy = (y2 - y1) if y2 != y1 else 1.0
        hit ^= crosses & (u < (x2 - x1) * (level - y1) / dy + x1)
    return hit


@dataclass
class MaskResult:
    """What a mask test found: ``passed``; ``hit_ratio`` (the share of the folded samples inside the mask, 0 .. 1), ``hit_bins`` (the histogram cells
    inside the mask that hold samples), ``margin_pct`` (see the module doc; -100 when the top / bottom limits are hit whatever the polygons), ``samples``
    (the weight of the density) and the ``mask`` name."""
    mask: str
    passed: bool
    hit_ratio: float
    hit_bins: int
    margin_pct: float
    samples: float = field(default=0.0)

    def to_dict(self) -> Dict[str, Any]:
        return {"mask": self.mask, "passed": self.passed, "hit_ratio": self.hit_ratio, "hit_bins": self.hit_bins, "margin_pct": self.margin_pct,
                "samples": self.samples}


def evaluate(acc: EyeAccumulator, mask: EyeMask, allowed: float = 0.0) -> MaskResult:
    """Test the density of ``acc`` against ``mask``; ``allowed`` is the hit ratio that still passes. ``EyeError`` when the eye holds no data."""
    metrics = acc.metrics()
    total = float(acc.counts.sum())
    if not metrics or total <= 0:
        raise EyeError("the eye holds no data to test")
    if getattr(acc, "clock", False):
        raise EyeError("a clock folded on its period has no bit eyes to put a mask on: give the bit rate as twice its frequency (its bit time)")
    low, high = metrics["low_v"], metrics["high_v"]
    if not high > low:
        raise EyeError("the eye has no two levels to measure the mask against")
    counts = acc.counts
    u = np.mod(acc.x_centres() - getattr(acc, "shift", 0.0), 1.0)[None, :]                  # (the place in the bit: the crossing at 0, the middle at 0.5)
    level = ((acc.y_centres() - low) / (high - low))[:, None]
    limits = np.zeros(counts.shape, dtype=bool)
    if mask.top is not None:
        limits |= level > mask.top
    if mask.bottom is not None:
        limits |= level < mask.bottom

    def hits(factor: float) -> np.ndarray:
        region = limits.copy()
        for poly in mask.scaled(factor).polygons:
            region |= inside(poly, u, level)
        return region

    region = hits(1.0)
    ratio = float(counts[region].sum() / total)
    bins = int(np.count_nonzero(counts[region] > 0))
    lo_f, hi_f = 0.0, MAX_SCALE
    if float(counts[hits(0.0)].sum() / total) > allowed:
        margin = -100.0                                                    # (the limits alone fail: no size of polygon helps)
    elif float(counts[hits(MAX_SCALE)].sum() / total) <= allowed:
        margin = (MAX_SCALE - 1.0) * 100.0
    else:
        for _ in range(SEARCH_STEPS):
            mid = 0.5 * (lo_f + hi_f)
            if float(counts[hits(mid)].sum() / total) <= allowed:
                lo_f = mid
            else:
                hi_f = mid
        margin = (lo_f - 1.0) * 100.0
    return MaskResult(mask.name, ratio <= allowed, ratio, bins, round(margin, 2), total)
