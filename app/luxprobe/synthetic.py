"""Synthetic hardware for LuxProbe: a small numpy rasteriser and a virtual front panel photographed by a virtual camera.

The panel (``DemoBoard``) has a 4-digit 7-segment display (scanned in two groups, as a multiplexed display is), a steady and a blinking
lamp, a needle dial, an analog clock, a character LCD and a rolling counter. ``CameraView`` shows it from an angle with noise, uneven light
and optionally a reflection. It is the *simulated* LuxProbe device (so the panel, the scripts and the tests run without a camera) and the
test material for every decoder: ``seven_segment_image``, ``led_image``, ``dial_image`` ... draw one instrument each.

Nothing here is used by the vision code itself.
"""
from __future__ import annotations

import functools
import math
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import geometry, imageops
from .config import ProbeConfig
from .decoders import seven_segment as _seg7
from .decoders import fourteen_segment as _seg14
from .sources import Frame, FrameSource, register_source

Colour = Tuple[float, float, float]


# ------------------------------------------------------------------------------------------------------------------- rasteriser
class Canvas:
    """A float RGB picture with antialiased polygons, lines, discs and rectangles (convex shapes only)."""

    def __init__(self, w: int, h: int, bg: Colour = (0, 0, 0)) -> None:
        self.w, self.h = int(w), int(h)
        self.img = np.empty((self.h, self.w, 3), np.float32)
        self.img[:] = bg

    @classmethod
    def from_array(cls, img: np.ndarray) -> "Canvas":
        """A canvas that starts as a copy of a picture (float RGB)."""
        cv = cls.__new__(cls)
        cv.h, cv.w = img.shape[:2]
        cv.img = np.array(img, dtype=np.float32)
        return cv

    def _blend(self, box: Tuple[int, int, int, int], cov: np.ndarray, colour: Colour, alpha: float = 1.0) -> None:
        x0, y0, x1, y1 = box
        a = (cov * alpha)[:, :, None]
        self.img[y0:y1, x0:x1] = self.img[y0:y1, x0:x1] * (1 - a) + np.array(colour, np.float32) * a

    def _box(self, xmin: float, ymin: float, xmax: float, ymax: float) -> Optional[Tuple[int, int, int, int]]:
        x0, y0 = max(0, int(math.floor(xmin))), max(0, int(math.floor(ymin)))
        x1, y1 = min(self.w, int(math.ceil(xmax))), min(self.h, int(math.ceil(ymax)))
        return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None

    def polygon(self, pts: Sequence[Tuple[float, float]], colour: Colour, alpha: float = 1.0, ss: int = 3) -> None:
        p = np.asarray(pts, np.float64)
        box = self._box(p[:, 0].min(), p[:, 1].min(), p[:, 0].max() + 1, p[:, 1].max() + 1)
        if box is None:
            return
        x0, y0, x1, y1 = box
        xs = x0 + (np.arange((x1 - x0) * ss) + 0.5) / ss
        ys = y0 + (np.arange((y1 - y0) * ss) + 0.5) / ss
        gx, gy = np.meshgrid(xs, ys)
        area = sum(p[i, 0] * p[(i + 1) % len(p), 1] - p[(i + 1) % len(p), 0] * p[i, 1] for i in range(len(p)))
        sgn = 1.0 if area > 0 else -1.0
        inside = np.ones(gx.shape, bool)
        for i in range(len(p)):
            a, b = p[i], p[(i + 1) % len(p)]
            inside &= ((b[0] - a[0]) * (gy - a[1]) - (b[1] - a[1]) * (gx - a[0])) * sgn >= 0
        cov = inside.reshape(y1 - y0, ss, x1 - x0, ss).mean(axis=(1, 3))
        self._blend(box, cov, colour, alpha)

    def rect(self, x0: float, y0: float, x1: float, y1: float, colour: Colour, alpha: float = 1.0) -> None:
        """A rectangle with exact edge coverage (also for fractional coordinates)."""
        box = self._box(x0, y0, x1, y1)
        if box is None:
            return
        bx0, by0, bx1, by1 = box
        px = np.clip(np.minimum(np.arange(bx0, bx1) + 1, x1) - np.maximum(np.arange(bx0, bx1), x0), 0, 1)
        py = np.clip(np.minimum(np.arange(by0, by1) + 1, y1) - np.maximum(np.arange(by0, by1), y0), 0, 1)
        self._blend(box, np.outer(py, px).astype(np.float32), colour, alpha)

    def line(self, p0: Tuple[float, float], p1: Tuple[float, float], width: float, colour: Colour, alpha: float = 1.0) -> None:
        d = np.array(p1, np.float64) - np.array(p0, np.float64)
        n = math.hypot(*d)
        if n < 1e-9:
            return
        nx, ny = -d[1] / n * width / 2, d[0] / n * width / 2
        self.polygon([(p0[0] + nx, p0[1] + ny), (p1[0] + nx, p1[1] + ny), (p1[0] - nx, p1[1] - ny), (p0[0] - nx, p0[1] - ny)], colour, alpha)

    def disc(self, cx: float, cy: float, r: float, colour: Colour, alpha: float = 1.0, r_in: float = 0.0, ss: int = 3) -> None:
        box = self._box(cx - r - 1, cy - r - 1, cx + r + 1, cy + r + 1)
        if box is None:
            return
        x0, y0, x1, y1 = box
        xs = x0 + (np.arange((x1 - x0) * ss) + 0.5) / ss
        ys = y0 + (np.arange((y1 - y0) * ss) + 0.5) / ss
        gx, gy = np.meshgrid(xs, ys)
        d2 = (gx - cx) ** 2 + (gy - cy) ** 2
        inside = (d2 <= r * r) & (d2 >= r_in * r_in)
        self._blend(box, inside.reshape(y1 - y0, ss, x1 - x0, ss).mean(axis=(1, 3)), colour, alpha)

    def glow(self, cx: float, cy: float, r: float, colour: Colour, strength: float) -> None:
        """Light added around a point (a Gaussian of radius ``r``)."""
        box = self._box(cx - 3 * r, cy - 3 * r, cx + 3 * r, cy + 3 * r)
        if box is None:
            return
        x0, y0, x1, y1 = box
        gx, gy = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
        g = np.exp(-((gx - cx) ** 2 + (gy - cy) ** 2) / (2 * r * r)).astype(np.float32) * strength
        self.img[y0:y1, x0:x1] += g[:, :, None] * np.array(colour, np.float32)

    def uint8(self) -> np.ndarray:
        return np.clip(self.img + 0.5, 0, 255).astype(np.uint8)


def bar(p0: Tuple[float, float], p1: Tuple[float, float], thick: float) -> List[Tuple[float, float]]:
    """The hexagon of a segment: a bar from ``p0`` to ``p1`` with pointed ends."""
    d = np.array(p1, float) - np.array(p0, float)
    n = math.hypot(*d)
    d, nrm = d / n, np.array([-d[1], d[0]]) / n
    h = thick / 2
    a, b = np.array(p0, float), np.array(p1, float)
    pts = [a, a + d * h + nrm * h, b - d * h + nrm * h, b, b - d * h - nrm * h, a + d * h - nrm * h]
    return [(float(x), float(y)) for x, y in pts]


def _mix(a: Colour, b: Colour, t: float) -> Colour:
    return (a[0] * (1 - t) + b[0] * t, a[1] * (1 - t) + b[1] * t, a[2] * (1 - t) + b[2] * t)


# ---------------------------------------------------------------------------------------------------------------- 7-segment
def split_text(text: str, cells: int) -> List[Tuple[str, bool]]:
    """``[(character, decimal point after it)]`` for ``cells`` cells: the text right-aligned, ``12.5`` -> ``[(" ", F), ("1", F), ("2", T), ("5", F)]``."""
    items: List[Tuple[str, bool]] = []
    for ch in text:
        if ch == "." and items:
            items[-1] = (items[-1][0], True)
        else:
            items.append((ch, False))
    items = items[-cells:]
    return [(" ", False)] * (cells - len(items)) + items


def seven_segment_image(text: str, cells: int = 4, size: Tuple[int, int] = (320, 120), fg: Colour = (255, 60, 40), bg: Colour = (10, 8, 8),
                        ghost: float = 0.07, slant: float = 0.0, lit_cells: Optional[Sequence[int]] = None, dark_on_light: bool = False) -> np.ndarray:
    """A 7-segment display showing ``text``. ``lit_cells`` limits which characters are lit (a multiplexed display in one camera frame);
    ``dark_on_light`` draws dark segments on a light ground (an LCD); ``ghost`` is the faint outline of the unlit segments."""
    w, h = size
    cv = Canvas(w, h, bg)
    cw = w / cells
    for i, (ch, dp) in enumerate(split_text(text, cells)):
        on = set(_seg7.CHARSETS["all"].get(ch, [""])[0])
        lit = lit_cells is None or i in lit_cells
        x0, bw = i * cw + 0.12 * cw, 0.74 * cw
        y0, bh = 0.08 * h, 0.84 * h
        t = max(2.0, 0.15 * bw)
        left, right, top, bot, mid = x0 + t / 2, x0 + bw - t / 2, y0 + t / 2, y0 + bh - t / 2, y0 + bh / 2
        g = 0.85 * t
        sh = math.tan(math.radians(slant))

        def pt(x: float, y: float) -> Tuple[float, float]:
            return x + sh * (mid - y), y
        segs = {"a": ((left + g, top), (right - g, top)), "b": ((right, top + g), (right, mid - g * 0.4)), "c": ((right, mid + g * 0.4), (right, bot - g)),
                "d": ((left + g, bot), (right - g, bot)), "e": ((left, mid + g * 0.4), (left, bot - g)), "f": ((left, top + g), (left, mid - g * 0.4)),
                "g": ((left + g, mid), (right - g, mid))}
        for name, (a, b) in segs.items():
            if name in on and lit:
                colour = fg
            else:
                colour = _mix(bg, fg, ghost)
            cv.polygon(bar(pt(*a), pt(*b), t), colour)
        cv.disc(*pt(x0 + bw + 0.1 * cw, bot), 0.6 * t, fg if (dp and lit) else _mix(bg, fg, ghost))
    img = cv.uint8()
    return 255 - img if dark_on_light else img


def fourteen_segment_image(text: str, cells: int = 8, size: Tuple[int, int] = (480, 90), fg: Colour = (80, 255, 120), bg: Colour = (8, 12, 8),
                           ghost: float = 0.07) -> np.ndarray:
    """A 14-segment display showing ``text``."""
    w, h = size
    cv = Canvas(w, h, bg)
    cw = w / cells
    for i, (ch, dp) in enumerate(split_text(text, cells)):
        table = _seg14.CHARSETS["alnum"].get(ch.upper() if ch.upper() in _seg14.LETTERS else ch, [""])
        on = set(table[0])
        x0, bw = i * cw + 0.12 * cw, 0.74 * cw
        y0, bh = 0.08 * h, 0.84 * h
        t = max(2.0, 0.13 * bw)
        left, right, top, bot, mid, cx = x0 + t / 2, x0 + bw - t / 2, y0 + t / 2, y0 + bh - t / 2, y0 + bh / 2, x0 + bw / 2
        g = 0.8 * t
        segs = {"a": ((left + g, top), (right - g, top)), "b": ((right, top + g), (right, mid - g * 0.4)), "c": ((right, mid + g * 0.4), (right, bot - g)),
                "d": ((left + g, bot), (right - g, bot)), "e": ((left, mid + g * 0.4), (left, bot - g)), "f": ((left, top + g), (left, mid - g * 0.4)),
                "p": ((left + g, mid), (cx - g * 0.5, mid)), "q": ((cx + g * 0.5, mid), (right - g, mid)),
                "i": ((cx, top + g), (cx, mid - g * 0.5)), "l": ((cx, mid + g * 0.5), (cx, bot - g)),
                "h": ((left + g * 1.1, top + g * 1.1), (cx - g * 0.7, mid - g * 0.7)), "j": ((right - g * 1.1, top + g * 1.1), (cx + g * 0.7, mid - g * 0.7)),
                "k": ((left + g * 1.1, bot - g * 1.1), (cx - g * 0.7, mid + g * 0.7)), "m": ((right - g * 1.1, bot - g * 1.1), (cx + g * 0.7, mid + g * 0.7))}
        for name, (a, b) in segs.items():
            cv.polygon(bar(a, b, t), fg if name in on else _mix(bg, fg, ghost))
        cv.disc(x0 + bw + 0.1 * cw, bot, 0.6 * t, fg if dp else _mix(bg, fg, ghost))
    return cv.uint8()


# -------------------------------------------------------------------------------------------------------------------- lamp
def led_image(size: Tuple[int, int] = (80, 80), level: float = 1.0, colour: Colour = (40, 255, 90), bg: Colour = (24, 26, 30)) -> np.ndarray:
    """A lamp in a bezel; ``level`` 0 is off (a dim lens), 1 fully on (a bright lens with a white-hot core and a glow)."""
    w, h = size
    cv = Canvas(w, h, bg)
    cx, cy, r = w / 2, h / 2, min(w, h) * 0.30
    cv.disc(cx, cy, r * 1.25, (70, 72, 78))
    cv.disc(cx, cy, r * 1.1, (14, 14, 16))
    lens = _mix(_mix(bg, colour, 0.18), colour, level)
    cv.disc(cx, cy, r, lens)
    if level > 0:
        cv.disc(cx, cy, r * 0.5, _mix(lens, (255, 255, 255), 0.65 * level))
        cv.glow(cx, cy, r * 1.1, colour, 0.35 * level)
    return cv.uint8()


# -------------------------------------------------------------------------------------------------------------------- dial
def _polar(cx: float, cy: float, r: float, angle: float) -> Tuple[float, float]:
    a = math.radians(angle)
    return cx + r * math.sin(a), cy - r * math.cos(a)


@functools.lru_cache(maxsize=8)
def _dial_face(size: Tuple[int, int], min_angle: float, max_angle: float, ticks: int, face: Colour, ink: Colour) -> np.ndarray:
    w, h = size
    cv = Canvas(w, h, (60, 62, 68))
    cx, cy, R = w / 2, h / 2, min(w, h) / 2 * 0.94
    cv.disc(cx, cy, R, ink)
    cv.disc(cx, cy, R * 0.96, face)
    for k in range(ticks):
        a = min_angle + (max_angle - min_angle) * k / max(ticks - 1, 1)
        cv.line(_polar(cx, cy, R * 0.84, a), _polar(cx, cy, R * 0.94, a), max(2.0, R * 0.025), ink)
    return cv.img


def dial_image(angle: float, size: Tuple[int, int] = (240, 240), min_angle: float = -135.0, max_angle: float = 135.0, ticks: int = 11,
               face: Colour = (232, 230, 218), ink: Colour = (24, 24, 30), needle_colour: Optional[Colour] = None) -> np.ndarray:
    """A dial with its needle at ``angle`` (degrees clockwise from up): a face, a scale of ticks over ``min_angle`` .. ``max_angle``, a hub."""
    w, h = size
    cv = Canvas.from_array(_dial_face((w, h), min_angle, max_angle, ticks, face, ink))
    cx, cy, R = w / 2, h / 2, min(w, h) / 2 * 0.94
    col = needle_colour or ink
    tip, tail = _polar(cx, cy, R * 0.80, angle), _polar(cx, cy, R * 0.16, angle + 180)
    cv.polygon([tail, _polar(cx, cy, R * 0.05, angle + 90), tip, _polar(cx, cy, R * 0.05, angle - 90)], col)
    cv.disc(cx, cy, R * 0.07, col)
    return cv.uint8()


# ------------------------------------------------------------------------------------------------------------------ clock
@functools.lru_cache(maxsize=8)
def _clock_face(size: Tuple[int, int], face: Colour, ink: Colour) -> np.ndarray:
    w, h = size
    cv = Canvas(w, h, (60, 62, 68))
    cx, cy, R = w / 2, h / 2, min(w, h) / 2 * 0.94
    cv.disc(cx, cy, R, ink)
    cv.disc(cx, cy, R * 0.96, face)
    for k in range(12):
        cv.line(_polar(cx, cy, R * (0.80 if k % 3 else 0.72), k * 30), _polar(cx, cy, R * 0.92, k * 30), max(2.0, R * (0.03 if k % 3 else 0.05)), ink)
    return cv.img


def clock_image(hour: int, minute: int, second: Optional[float] = None, size: Tuple[int, int] = (240, 240), face: Colour = (240, 240, 235),
                ink: Colour = (22, 22, 28)) -> np.ndarray:
    """An analog clock face showing ``hour`` : ``minute`` (and ``second``)."""
    w, h = size
    cv = Canvas.from_array(_clock_face((w, h), face, ink))
    cx, cy, R = w / 2, h / 2, min(w, h) / 2 * 0.94
    s = 0.0 if second is None else float(second)
    m_f = minute + s / 60.0
    a_h = (hour % 12) * 30 + m_f * 0.5
    cv.line(_polar(cx, cy, R * 0.05, a_h + 180), _polar(cx, cy, R * 0.50, a_h), max(4.0, R * 0.075), ink)
    cv.line(_polar(cx, cy, R * 0.08, m_f * 6 + 180), _polar(cx, cy, R * 0.78, m_f * 6), max(3.0, R * 0.045), ink)
    if second is not None:
        cv.line(_polar(cx, cy, R * 0.16, s * 6 + 180), _polar(cx, cy, R * 0.86, s * 6), max(2.0, R * 0.018), (150, 20, 20))
    cv.disc(cx, cy, R * 0.06, ink)
    return cv.uint8()


# --------------------------------------------------------------------------------------------------------- dot-matrix text
FONT = {
    "0": "01110 10001 10011 10101 11001 10001 01110", "1": "00100 01100 00100 00100 00100 00100 01110", "2": "01110 10001 00001 00010 00100 01000 11111",
    "3": "11110 00001 00001 01110 00001 00001 11110", "4": "00010 00110 01010 10010 11111 00010 00010", "5": "11111 10000 11110 00001 00001 10001 01110",
    "6": "00110 01000 10000 11110 10001 10001 01110", "7": "11111 00001 00010 00100 01000 01000 01000", "8": "01110 10001 10001 01110 10001 10001 01110",
    "9": "01110 10001 10001 01111 00001 00010 01100", ".": "00000 00000 00000 00000 00000 01100 01100", "-": "00000 00000 00000 11111 00000 00000 00000",
    ":": "00000 01100 01100 00000 01100 01100 00000", " ": "00000 00000 00000 00000 00000 00000 00000",
    "A": "01110 10001 10001 11111 10001 10001 10001", "C": "01110 10001 10000 10000 10000 10001 01110", "E": "11111 10000 10000 11110 10000 10000 11111",
    "F": "11111 10000 10000 11110 10000 10000 10000", "H": "10001 10001 10001 11111 10001 10001 10001", "K": "10001 10010 10100 11000 10100 10010 10001",
    "L": "10000 10000 10000 10000 10000 10000 11111", "M": "10001 11011 10101 10101 10001 10001 10001", "O": "01110 10001 10001 10001 10001 10001 01110",
    "P": "11110 10001 10001 11110 10000 10000 10000", "R": "11110 10001 10001 11110 10100 10010 10001", "S": "01111 10000 10000 01110 00001 00001 11110",
    "T": "11111 00100 00100 00100 00100 00100 00100", "U": "10001 10001 10001 10001 10001 10001 01110", "V": "10001 10001 10001 10001 10001 01010 00100",
    "W": "10001 10001 10001 10101 10101 11011 10001", "X": "10001 10001 01010 00100 01010 10001 10001"}
GLYPHS = {k: [[c == "1" for c in row] for row in v.split()] for k, v in FONT.items()}


def draw_glyph(cv: Canvas, ch: str, x: float, y: float, dot: float, colour: Colour, gap: float = 0.0, ghost: Optional[Colour] = None) -> None:
    """One 5x7 character with its top left corner at ``(x, y)``, every dot a square of ``dot`` pixels (``gap`` pixels smaller than its pitch)."""
    rows = GLYPHS.get(ch, GLYPHS[" "])
    for r, row in enumerate(rows):
        for c, on in enumerate(row):
            if on:
                cv.rect(x + c * dot + gap / 2, y + r * dot + gap / 2, x + (c + 1) * dot - gap / 2, y + (r + 1) * dot - gap / 2, colour)
            elif ghost is not None:
                cv.rect(x + c * dot + gap / 2, y + r * dot + gap / 2, x + (c + 1) * dot - gap / 2, y + (r + 1) * dot - gap / 2, ghost)


def lcd_text_image(text: str, chars: int = 10, size: Tuple[int, int] = (420, 70), ink: Colour = (20, 30, 20), bg: Colour = (150, 175, 120),
                   dot_gap: float = 1.0) -> np.ndarray:
    """A character LCD (dark dot-matrix text on a green-grey ground), ``chars`` characters of ``text`` left-aligned in fixed cells."""
    w, h = size
    cv = Canvas(w, h, bg)
    cw = w / chars
    dot = min(cw * 0.78 / 5, h * 0.8 / 7)
    ghost = _mix(bg, ink, 0.07)
    for i, ch in enumerate(text[:chars].ljust(chars)):
        draw_glyph(cv, ch, i * cw + (cw - 5 * dot) / 2, (h - 7 * dot) / 2, dot, ink, dot_gap, ghost)
    return cv.uint8()


# ----------------------------------------------------------------------------------------------------------------- counter
def counter_image(positions: Sequence[float], size: Tuple[int, int] = (360, 90), ink: Colour = (22, 22, 26), paper: Colour = (232, 230, 220),
                  pitch: float = 1.0) -> np.ndarray:
    """A rolling counter: one wheel per entry of ``positions`` (0..10: the digit and how far the wheel has turned towards the next one)."""
    w, h = size
    n = len(positions)
    cv = Canvas(w, h, (50, 52, 58))
    cw = w / n
    for i, pos in enumerate(positions):
        x0, x1 = i * cw + 3, (i + 1) * cw - 3
        y0, y1 = 0.0, float(h)                                                   # (the windows fill the region's height: the drum's pitch is the region's height)
        win = Canvas(int(round(x1 - x0)), int(round(y1 - y0)), paper)
        gh = win.h * 0.66
        dot = gh / 7
        base = int(math.floor(pos)) % 10
        frac = pos - math.floor(pos)
        for k, digit in ((-1, (base - 1) % 10), (0, base), (1, (base + 1) % 10)):
            cy = win.h / 2 + (k - frac) * win.h * pitch
            draw_glyph(win, str(digit), (win.w - 5 * dot) / 2, cy - gh / 2, dot, ink)
        cv.img[int(y0):int(y0) + win.h, int(x0):int(x0) + win.w] = win.img
    return cv.uint8()


# ------------------------------------------------------------------------------------------------------------- virtual panel
PLANE = (960, 600)                                       # the panel as seen straight on, in pixels
PANEL = {"display": (40, 40, 380, 150), "lamp_ok": (450, 50, 100, 100), "lamp_fault": (570, 50, 100, 100), "dial": (700, 30, 230, 230),
         "lcd": (40, 230, 400, 70), "counter": (40, 340, 360, 90), "clock": (700, 320, 230, 230)}
# where the panel lies in the camera picture (corners as shares of the picture), seen from the left and slightly above
CAMERA_QUAD = [[0.07, 0.10], [0.93, 0.17], [0.94, 0.93], [0.05, 0.88]]


class DemoBoard:
    """The virtual front panel. ``state(t)`` is what it shows at time ``t`` (seconds); ``render(t, seq)`` is the picture seen straight on.

    The display scans: in an even frame only the 1st and 3rd digit are lit, in an odd one the 2nd and 4th (``mux``), the way a multiplexed
    display looks to a camera that does not know its scan."""

    def __init__(self, seed: int = 1, mux: bool = True) -> None:
        self.seed, self.mux = seed, mux
        self.fixed: Dict[str, Any] = {}                  # what to show instead of the moving values: ``lcd`` (text), ``counter`` (the wheels' digits)
        self._cache: Dict[tuple, np.ndarray] = {}

    def state(self, t: float) -> Dict[str, Any]:
        volts = 12.0 + 0.07 * (int(t / 1.5) % 40)                      # (a supply's reading changes now and then, it does not wobble every frame)
        return {"volts": round(volts, 2), "lamp_ok": True, "lamp_fault": (t % 2.0) < 1.0, "dial": -60.0 + 50.0 * math.sin(t / 2.2),
                "clock": (int(10 + t / 3600) % 12, int(8 + t / 60) % 60, t % 60.0),
                "temp": round(20.0 + 5.0 * math.sin(t / 5.0), 1), "count": int(1230 + t / 2.0)}

    def _cached(self, key: tuple, make) -> np.ndarray:
        img = self._cache.get(key)
        if img is None:
            if len(self._cache) > 400:
                self._cache.clear()
            img = self._cache[key] = make()
        return img

    def render(self, t: float, seq: int = 0) -> np.ndarray:
        s = self.state(t)
        out = np.empty((PLANE[1], PLANE[0], 3), np.uint8)
        out[:] = (46, 48, 56)

        def put(key: str, img: np.ndarray) -> None:
            x, y, w, h = PANEL[key]
            out[y:y + h, x:x + w] = img[:h, :w]
        lit = ((seq % 2), (seq % 2) + 2) if self.mux else None
        put("display", self._cached(("display", s["volts"], lit), lambda: seven_segment_image(f"{s['volts']:.2f}", 4, PANEL["display"][2:], lit_cells=lit)))
        put("lamp_ok", self._cached(("ok",), lambda: led_image(PANEL["lamp_ok"][2:], 1.0, (40, 255, 90))))
        put("lamp_fault", self._cached(("fault", s["lamp_fault"]), lambda: led_image(PANEL["lamp_fault"][2:], 1.0 if s["lamp_fault"] else 0.0, (255, 40, 30))))
        angle = round(s["dial"] * 2) / 2
        put("dial", self._cached(("dial", angle), lambda: dial_image(angle, PANEL["dial"][2:])))
        lcd = self.fixed.get("lcd", f"TEMP {s['temp']:4.1f}C")
        put("lcd", self._cached(("lcd", lcd), lambda: lcd_text_image(lcd, 10, PANEL["lcd"][2:])))
        wheels = tuple(self.fixed.get("counter", [int(c) for c in f"{s['count']:06d}"]))
        put("counter", self._cached(("counter", wheels), lambda: counter_image(wheels, PANEL["counter"][2:])))
        h, m, sec = s["clock"]
        sec = round(sec * 2) / 2
        put("clock", self._cached(("clock", h, m, sec), lambda: clock_image(h, m, sec, PANEL["clock"][2:])))
        return out


def demo_regions(plane: Tuple[int, int] = PLANE) -> Dict[str, List[float]]:
    """The panel's regions as ``[x, y, w, h]`` shares of the plane."""
    return {k: [x / plane[0], y / plane[1], w / plane[0], h / plane[1]] for k, (x, y, w, h) in PANEL.items()}


def demo_config() -> ProbeConfig:
    """The profile of the virtual panel: its camera corners and seven regions, with the characters of the LCD and the digits of the counter
    already taught (from clean pictures of the panel)."""
    from .pipeline import Pipeline
    r = demo_regions()
    cfg = ProbeConfig(quad=[list(p) for p in CAMERA_QUAD], plane=[640, 400])        # (the plane has the panel's own aspect: 960 x 600)
    cfg.add_roi("display", r["display"], "seven_segment", {"digits": 4}, unit="V")
    cfg.add_roi("power_led", r["lamp_ok"], "led")
    cfg.add_roi("fault_led", r["lamp_fault"], "led")
    cfg.add_roi("pressure", r["dial"], "dial", {"min_value": 0.0, "max_value": 10.0}, unit="bar")
    cfg.add_roi("lcd", r["lcd"], "lcd_text", {"chars": 10})
    cfg.add_roi("counter", r["counter"], "rolling_counter", {"wheels": 6})
    cfg.add_roi("clock", r["clock"], "clock", {"seconds": True})
    board = DemoBoard(mux=False)
    view = CameraView(board, (640, 400), noise=0.0)                          # (taught through the camera path: the same blur and scale as later)
    lamps = Pipeline(ProbeConfig(rois=[cfg.roi("power_led"), cfg.roi("fault_led")], quad=cfg.quad, plane=cfg.plane))
    lamps.warmup = False
    lamps.process(view.frame(0.5, 0), t_ns=1)                                # (the fault lamp is lit in the first second of every two)
    lamps.teach("power_led", state="on", color="green")
    lamps.teach("fault_led", state="on", color="red")
    lamps.reset()
    lamps.process(view.frame(1.5, 0), t_ns=1)
    lamps.teach("fault_led", state="off")
    pipe = Pipeline(ProbeConfig(rois=[cfg.roi("lcd"), cfg.roi("counter")], quad=cfg.quad, plane=cfg.plane))
    pipe.warmup = False
    for text, count in (("TEMP 01.2C", "012345"), ("TEMP 34.5C", "678901"), ("TEMP 67.8C", "234567"), ("TEMP 90.0C", "890123")):
        board.fixed = {"lcd": text, "counter": [int(c) for c in count]}
        pipe.reset()
        pipe.process(view.frame(0.0, 0), t_ns=1)
        pipe.teach("lcd", text=text)
        pipe.teach("counter", text=count)
    return cfg


class CameraView:
    """The virtual panel seen by a camera: perspective from ``quad``, uneven light, noise and (``glare`` > 0) a reflection of a lamp."""

    def __init__(self, board: Optional[DemoBoard] = None, size: Tuple[int, int] = (640, 400), noise: float = 2.5, glare: float = 0.0, seed: int = 1,
                 quad: Optional[Sequence[Sequence[float]]] = None) -> None:
        self.board = board or DemoBoard()
        self.size, self.noise, self.glare = size, noise, glare
        self.rng = np.random.default_rng(seed)
        q = quad or CAMERA_QUAD
        pts = [(x * size[0], y * size[1]) for x, y in q]
        self.h_plane_to_cam = geometry.plane_to_frame(pts, PLANE[0], PLANE[1])
        h_cam_to_plane = np.linalg.inv(self.h_plane_to_cam)
        gx, gy = np.meshgrid(np.arange(size[0]) + 0.5, np.arange(size[1]) + 0.5)
        u, v = geometry.apply(h_cam_to_plane, gx, gy)
        inside = (u >= 0) & (u < PLANE[0]) & (v >= 0) & (v < PLANE[1])
        light = (0.82 + 0.18 * (gx / size[0]) * (1.0 - 0.3 * gy / size[1])).astype(np.float32)[:, :, None]
        plan = imageops.bilinear_plan(PLANE[1], PLANE[0], u, v)
        # the light and the "outside the panel" are folded into the sampling weights: one gather per corner per picture
        self._plan = plan
        self._weights = plan.weights * (light * inside[:, :, None])[None]
        self._outside = (np.float32(28.0) * light * (~inside)[:, :, None]).astype(np.float32)
        self._noise = self.rng.normal(0.0, max(self.noise, 1e-6), (8, size[1], size[0], 1)).astype(np.float32)        # a bank of noise pictures, reused in turn
        self._glare = None
        if self.glare > 0:
            cv = Canvas(size[0], size[1])
            cv.glow(size[0] * 0.30, size[1] * 0.62, size[1] * 0.12, (255, 255, 255), float(self.glare))
            self._glare = cv.img

    def frame(self, t: float, seq: int = 0) -> np.ndarray:
        plane = self.board.render(t, seq)
        flat = plane.reshape(-1, 3)
        i, wt, w = self._plan.idx, self._weights, self._plan.w
        img = flat[i] * wt[0] + flat[i + 1] * wt[1] + flat[i + w] * wt[2] + flat[i + w + 1] * wt[3] + self._outside
        if self._glare is not None:
            img = img + self._glare
        if self.noise > 0:
            img = img + self._noise[(seq + int(t * 7)) % 8]
        return np.clip(img + 0.5, 0, 255).astype(np.uint8)


@register_source
class SyntheticSource(FrameSource):
    """The virtual panel photographed by the virtual camera, paced like a real camera: ``SyntheticSource(fps=10, noise=2.5, glare=0.0,
    mux=True, size=(640, 400), seed=1)``. The simulated LuxProbe device uses it. The pictures are made by a thread of their own, so that
    making one and analysing the one before overlap, as a real camera's do."""
    kind = "synthetic"
    label = "Simulated panel"

    def __init__(self, fps: float = 10.0, noise: float = 2.5, glare: float = 0.0, mux: bool = True, size: Sequence[int] = (640, 400), seed: int = 1,
                 **options: Any) -> None:
        super().__init__(**options)
        self.fps = float(fps)
        self._view = CameraView(DemoBoard(seed, bool(mux)), (int(size[0]), int(size[1])), float(noise), float(glare), int(seed))
        self._cond = threading.Condition()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._frame: Optional[Frame] = None
        self._given = 0

    @classmethod
    def enumerate(cls) -> List[Dict[str, Any]]:
        return [{"id": "demo", "name": "Simulated panel"}]

    def _run(self) -> None:
        t0 = nxt = time.monotonic()
        seq = 0
        while not self._stop.is_set():
            wait = nxt - time.monotonic()
            if wait > 0 and self._stop.wait(wait):
                break
            nxt = max(nxt + 1.0 / self.fps, time.monotonic() - 1.0 / self.fps)
            seq += 1
            img = self._view.frame(time.monotonic() - t0, seq)
            with self._cond:
                self._frame = Frame(img, time.monotonic_ns(), seq)
                self._cond.notify_all()

    def open(self) -> None:
        self.info = {"camera": "Simulated panel"}
        self._stop.clear()
        self._frame, self._given = None, 0
        self._thread = threading.Thread(target=self._run, name="luxprobe-synthetic", daemon=True)
        self._thread.start()

    def read(self, timeout: float = 0.5) -> Optional[Frame]:
        with self._cond:
            if not self._cond.wait_for(lambda: self._frame is not None and self._frame.seq != self._given, timeout):
                return None
            self._given = self._frame.seq                                   # type: ignore[union-attr]
            return self._frame

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2.0)
            self._thread = None

    @property
    def size(self) -> Optional[Tuple[int, int]]:
        return self._view.size
