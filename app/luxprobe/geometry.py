"""Geometry of LuxProbe: the 4-point perspective warp that squares the hardware plane, and the sampling of one region of it.

The *plane* is the front of the hardware as if seen straight on: a rectangle of ``plane_w x plane_h`` pixels. The user marks its four
corners in the camera image (the *quad*, top-left, top-right, bottom-right, bottom-left); ``plane_to_frame`` is the homography from the
plane to the camera frame. A region of interest is a rectangle of the plane, and ``warp_patch`` samples just that rectangle from the
camera frame (inverse mapping, bilinear), so the cost follows the size of the regions, not the size of the frame.
"""
from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

import numpy as np

from . import imageops

Point = Tuple[float, float]
_PLANS: Dict[tuple, "imageops.SamplePlan"] = {}          # sampling plans of the regions seen so far (the geometry of a profile repeats every frame)
_PLAN_LIMIT = 96


class GeometryError(ValueError):
    pass


def homography(src: Sequence[Point], dst: Sequence[Point]) -> np.ndarray:
    """The 3x3 matrix ``H`` with ``dst ~ H @ src`` for four point pairs (direct linear transform, the 8 unknowns solved exactly)."""
    if len(src) != 4 or len(dst) != 4:
        raise GeometryError("a perspective warp needs exactly four point pairs")
    a, b = [], []
    for (x, y), (u, v) in zip(src, dst):
        a.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        b.append(u)
        a.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        b.append(v)
    try:
        h = np.linalg.solve(np.array(a, dtype=np.float64), np.array(b, dtype=np.float64))
    except np.linalg.LinAlgError:
        raise GeometryError("the four points are degenerate (three of them in a line, or two the same)") from None
    return np.append(h, 1.0).reshape(3, 3)


def apply(h: np.ndarray, x, y):
    """Map points through a homography; ``x`` and ``y`` are numbers or arrays."""
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    d = h[2, 0] * x + h[2, 1] * y + h[2, 2]
    d = np.where(np.abs(d) < 1e-12, 1e-12, d)
    return (h[0, 0] * x + h[0, 1] * y + h[0, 2]) / d, (h[1, 0] * x + h[1, 1] * y + h[1, 2]) / d


def order_quad(points: Sequence[Point]) -> List[Point]:
    """The four corners in the order top-left, top-right, bottom-right, bottom-left, whatever order they were given in."""
    pts = np.asarray(points, dtype=np.float64).reshape(4, 2)
    s = pts.sum(axis=1)
    d = pts[:, 0] - pts[:, 1]
    tl, br = pts[np.argmin(s)], pts[np.argmax(s)]
    tr, bl = pts[np.argmax(d)], pts[np.argmin(d)]
    return [(float(p[0]), float(p[1])) for p in (tl, tr, br, bl)]


def quad_is_valid(quad: Sequence[Point]) -> bool:
    """A usable quad is convex (all turns the same way) and not flat."""
    p = np.asarray(quad, dtype=np.float64).reshape(4, 2)
    signs = []
    for i in range(4):
        a, b, c = p[i], p[(i + 1) % 4], p[(i + 2) % 4]
        signs.append((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]))
    signs = np.array(signs)
    return bool(np.all(signs > 1e-9) or np.all(signs < -1e-9))


def quad_size(quad: Sequence[Point]) -> Tuple[float, float]:
    """Mean width and height of a quad in its own units (the edge lengths averaged): the size the plane has in camera pixels."""
    p = np.asarray(quad, dtype=np.float64).reshape(4, 2)
    w = (np.hypot(*(p[1] - p[0])) + np.hypot(*(p[2] - p[3]))) / 2.0
    h = (np.hypot(*(p[3] - p[0])) + np.hypot(*(p[2] - p[1]))) / 2.0
    return float(w), float(h)


def plane_to_frame(quad_px: Sequence[Point], plane_w: float, plane_h: float) -> np.ndarray:
    """Homography from the plane (0..plane_w, 0..plane_h) to the camera frame, given the quad's corners in camera pixels."""
    if not quad_is_valid(quad_px):
        raise GeometryError("the four corners must form a convex quadrilateral (top-left, top-right, bottom-right, bottom-left)")
    corners = [(0.0, 0.0), (plane_w, 0.0), (plane_w, plane_h), (0.0, plane_h)]
    return homography(corners, quad_px)


def warp_patch(frame: np.ndarray, h_plane_to_frame: np.ndarray, x0: float, y0: float, w: float, h: float, out_w: int, out_h: int) -> np.ndarray:
    """The rectangle ``(x0, y0, w, h)`` of the plane as a ``uint8`` RGB image of ``out_h x out_w`` pixels sampled from ``frame``."""
    out_w, out_h = max(1, int(out_w)), max(1, int(out_h))
    cv2 = imageops.opencv_module()
    if cv2 is not None:
        sx, sy = w / out_w, h / out_h
        a = np.array([[sx, 0, x0 + 0.5 * sx], [0, sy, y0 + 0.5 * sy], [0, 0, 1.0]])                  # output pixel centre -> plane
        t = np.array([[1, 0, -0.5], [0, 1, -0.5], [0, 0, 1.0]])                                      # our pixel convention -> OpenCV's
        m = t @ h_plane_to_frame @ a
        return cv2.warpPerspective(frame, m, (out_w, out_h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    key = (frame.shape[0], frame.shape[1], h_plane_to_frame.tobytes(), float(x0), float(y0), float(w), float(h), out_w, out_h)
    plan = _PLANS.get(key)
    if plan is None:
        xs = x0 + (np.arange(out_w, dtype=np.float64) + 0.5) * (w / out_w)
        ys = y0 + (np.arange(out_h, dtype=np.float64) + 0.5) * (h / out_h)
        px, py = np.meshgrid(xs, ys)
        u, v = apply(h_plane_to_frame, px, py)
        plan = imageops.bilinear_plan(frame.shape[0], frame.shape[1], u, v)
        if len(_PLANS) >= _PLAN_LIMIT:
            _PLANS.pop(next(iter(_PLANS)))
        _PLANS[key] = plan
    out = imageops.sample_plan(frame, plan)
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)
