"""Glyph handling shared by the text readers (LCD / OLED OCR, rolling counters): cut a line of text into characters, normalise a
character to a small canvas, keep a set of taught templates and find the nearest one.

Templates are learnt from the display itself (``Decoder.teach``): show the region a text, say what it is, and every character is
stored; a second teaching of the same character is averaged in. They are stored as small greyscale images, packed as base64, in the
region's decoder settings, so a profile carries them to another computer.
"""
from __future__ import annotations

import base64
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .. import imageops

GLYPH_H, GLYPH_W = 24, 16                               # the canvas of a character
CELL_H, CELL_W = 28, 18                                 # the canvas of one wheel of a counter


def split_columns(active: np.ndarray, min_gap: int = 1) -> List[Tuple[int, int]]:
    """The ``(first, last)`` columns of every run of foreground separated by at least ``min_gap`` empty columns."""
    cols = active.any(axis=0)
    runs: List[Tuple[int, int]] = []
    start: Optional[int] = None
    gap = 0
    last = 0
    for x, on in enumerate(cols):
        if on:
            if start is None:
                start = x
            gap = 0
            last = x
        elif start is not None:
            gap += 1
            if gap >= min_gap:
                runs.append((start, last))
                start = None
    if start is not None:
        runs.append((start, last))
    return runs


def equal_cells(width: int, n: int) -> List[Tuple[int, int]]:
    edges = np.linspace(0, width, n + 1)
    return [(int(round(edges[i])), max(int(round(edges[i])), int(round(edges[i + 1])) - 1)) for i in range(n)]


def line_rows(active: np.ndarray) -> Tuple[int, int]:
    """The first and last row of the line of text: the rows with at least a tenth of the foreground of the fullest row (a speck of noise
    above or below the text does not stretch the line); the whole patch when there is no foreground."""
    counts = active.sum(axis=1)
    rows = np.flatnonzero(counts >= max(1.0, 0.1 * counts.max())) if counts.size else np.array([], int)
    return (int(rows[0]), int(rows[-1])) if len(rows) else (0, active.shape[0] - 1)


def glyph_canvas(active: np.ndarray, x0: int, x1: int, y0: int, y1: int) -> np.ndarray:
    """One character as a ``GLYPH_H x GLYPH_W`` float image (0..1): the line's rows scaled to the canvas height, the columns cut to the
    ink of the character and scaled by the same factor (a narrow ``1`` stays narrow), centred, then blurred a little so that a pixel of
    misplacement does not matter."""
    cols = np.flatnonzero(active[y0:y1 + 1, x0:x1 + 1].any(axis=0))
    if len(cols):
        x0, x1 = x0 + int(cols[0]), x0 + int(cols[-1])
    crop = active[y0:y1 + 1, x0:x1 + 1].astype(np.float32)
    h, w = crop.shape
    scale = GLYPH_H / max(h, 1)
    nw = int(np.clip(round(w * scale), 1, GLYPH_W))
    img = imageops.resize(crop, GLYPH_H, nw)
    canvas = np.zeros((GLYPH_H, GLYPH_W), np.float32)
    off = (GLYPH_W - nw) // 2
    canvas[:, off:off + nw] = img
    return imageops.box_blur(canvas, 1)


def cell_canvas(active: np.ndarray, x0: int, x1: int) -> np.ndarray:
    """One wheel of a counter (its columns, all rows) as a ``CELL_H x CELL_W`` float image, blurred a little."""
    return imageops.box_blur(imageops.resize(active[:, x0:x1 + 1].astype(np.float32), CELL_H, CELL_W), 1)


def pack(img: np.ndarray) -> str:
    return base64.b64encode(np.clip(np.asarray(img) * 255.0 + 0.5, 0, 255).astype(np.uint8).tobytes()).decode("ascii")


def unpack(text: str, shape: Tuple[int, int]) -> np.ndarray:
    return np.frombuffer(base64.b64decode(text), dtype=np.uint8).reshape(shape).astype(np.float32) / 255.0


class TemplateSet:
    """Taught templates: ``{character: {"n": samples, "img": packed image}}`` of one canvas size."""

    def __init__(self, data: Optional[Dict[str, Any]], shape: Tuple[int, int]) -> None:
        self.shape = shape
        self.items: Dict[str, Tuple[int, np.ndarray]] = {}
        for ch, v in (data or {}).items():
            try:
                self.items[str(ch)] = (int(v["n"]), unpack(v["img"], shape))
            except (KeyError, ValueError, TypeError):
                continue                                        # (a template of another canvas size: ignored, to be taught again)

    def add(self, ch: str, img: np.ndarray) -> None:
        n, old = self.items.get(ch, (0, np.zeros(self.shape, np.float32)))
        self.items[ch] = (n + 1, (old * n + img) / (n + 1))

    def to_dict(self) -> Dict[str, Any]:
        return {ch: {"n": n, "img": pack(img)} for ch, (n, img) in sorted(self.items.items())}

    def __len__(self) -> int:
        return len(self.items)

    def classify(self, img: np.ndarray, allowed: Optional[Sequence[str]] = None) -> Tuple[str, float, float]:
        """``(character, distance, second distance)``: the nearest template by mean absolute difference (second: nearest of another character)."""
        best, d1, d2 = "", 9.0, 9.0
        for ch, (_n, t) in self.items.items():
            if allowed is not None and ch not in allowed:
                continue
            d = float(np.abs(t - img).mean())
            if d < d1:
                best, d2, d1 = ch, d1, d
            elif d < d2:
                d2 = d
        return best, d1, d2
