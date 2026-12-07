"""Meter digits and pointers read by a neural model.

``neural_digits`` works without any set-up: its model is built in (``neural.BuiltinDigits``, trained from drawn digits), and with ``cells`` = 0 it finds the digits, the
decimal point and a minus sign in the region by itself. Give it a model file (``.onnx`` or ``.tflite``, see ``neural.py``) and ``cells`` and it reads the equal cells of a
meter's wheels the way AI-on-the-edge-device does; ``neural_dials`` reads the pointer dials of a water or gas meter and needs such a model. The positions a model gives are
combined with the carries of the wheels exactly as the built-in rolling counter does (``counter.resolve_wheels``). Nothing is taught: the model is the training.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np

from .. import neural
from .base import NUMBER, TEXT, Decoder, Output, Param, ParamError, Patch, Reading, Shape, register_decoder
from .counter import resolve_wheels
from .glyphs import equal_cells, line_rows, split_columns

GLYPH_ASPECT = 20.0 / 32.0                                  # width / height of the picture a digit model takes
DIGIT_WIDTH = 0.62                                          # a digit's width as a share of its height (to cut up digits that touch)


def _params(digits: bool) -> Tuple[Param, ...]:
    unit = "Digits" if digits else "Pointers"
    ps = [
        Param("model", "path", "",  "Model file", ("Empty: the digit model that comes with LuxProbe (nothing to install or choose). Or the .onnx / .tflite model that classifies one digit picture "
                                                    if digits else "The .onnx / .tflite model that classifies one pointer picture ")
              + "(models of AI-on-the-edge-device work; see docs/LUXPROBE.md for their licence).", choices=("*.tflite", "*.onnx")),
        Param("model_type", "choice", "auto", "Model type", "What the model gives: class11 (digits 0-9 and N), class100 (positions 0.0-9.9), digit_cont (10 neurons), "
              "analog_cont (sine and cosine of the pointer). auto: from the number of values it returns.", choices=neural.MODEL_TYPES, advanced=digits),
        Param("cells", "int", 0 if digits else 4, unit, ("How many equal-width digits are in the region, left to right (the wheels of a counter). 0: the digits, the decimal point and a minus sign "
                                                          "are found in the picture (displays, printed digits).") if digits
              else "How many equal-width pointer dials are in the region, left to right.", min=0 if digits else 1, max=16),
    ]
    if digits:
        ps.append(Param("decimals", "int", 0, "Decimals", "With a fixed number of digits: how many of the rightmost ones are decimals (found automatically when the digits are).", min=0, max=8))
    ps += [
        Param("coupling", "choice", "step" if digits else "continuous", "Wheel coupling", "step: a wheel moves only while the one below it carries (an odometer). "
              "continuous: every dial turns all the time, 1/10 as fast as the one before it (the dials of a water or gas meter).", choices=("step", "continuous"), advanced=digits),
        Param("min_confidence", "float", 0.4, "Accept above", "A picture is accepted when the model is at least this sure (0..1).", min=0.0, max=1.0),
        Param("interpolate", "bool", False, "Fraction", "Report the position of the last " + ("wheel" if digits else "dial") + " between two counts instead of whole counts.", advanced=digits),
        Param("color_order", "choice", "rgb", "Colour order", "The channel order a model file was trained with.", choices=neural.COLOR_ORDERS, advanced=True),
        Param("input_range", "choice", "raw", "Input range", "What a model file's input expects: raw 0..255 (AI-on-the-edge), unit 0..1 or signed -1..1.",
              choices=neural.INPUT_RANGES, advanced=True),
        Param("swap_sincos", "bool", False, "Swap sine / cosine", "analog_cont models: the first output is the cosine and the second the sine.", advanced=True),
    ]
    return tuple(ps)


def find_glyphs(active: np.ndarray) -> Tuple[List[Tuple[int, int, int, int]], Optional[int], bool]:
    """The digits of a line in a thresholded picture: ``([(x0, y0, x1, y1)] boxes to cut out, the number of digits before a decimal point or None, whether a minus sign
    comes first)``. Columns without foreground, an eighth of the line's height wide, separate the characters (so that the segments of one digit and the dots of a dot-matrix font
    stay together); inside a run a small mark low on the line is a decimal point, a bar at mid height before the first digit a minus sign, and a run much wider than a digit
    is several digits that touch."""
    if not active.any():
        return [], None, False
    y0, y1 = line_rows(active)
    h = y1 - y0 + 1
    seg = active[y0:y1 + 1]
    gap = max(1, int(round(0.125 * h)))
    small = 0.3 * h
    boxes: List[Tuple[int, int, int, int]] = []
    dot_after: Optional[int] = None
    minus = False

    def emit(groups: List[Tuple[int, int, int, int]]) -> None:
        nonlocal minus
        xa, xb = min(g[0] for g in groups), max(g[1] for g in groups)
        top, bot, w = min(g[2] for g in groups), max(g[3] for g in groups), xb - xa + 1
        if not boxes and (bot - top + 1) <= 0.3 * h and w >= 0.25 * h and 0.3 * h <= (top + bot) / 2.0 <= 0.7 * h:
            minus = True
            return
        n = max(1, int(round(w / (DIGIT_WIDTH * h)))) if w > 1.5 * DIGIT_WIDTH * h else 1
        cuts = [xa]
        ink = seg[:, xa:xb + 1].sum(axis=0)
        for q in range(1, n):                                                            # touching digits: cut where the picture is thinnest near an equal share
            c, half = int(round(q * w / n)), max(1, int(round(0.25 * w / n)))
            lo, hi = max(1, c - half), min(w - 1, c + half + 1)
            cuts.append(xa + lo + int(np.argmin(ink[lo:hi])))
        cuts.append(xb + 1)
        for q in range(n):
            boxes.append((cuts[q], y0, max(cuts[q], cuts[q + 1] - 1), y1))

    for rx0, rx1 in split_columns(seg, gap):
        cur: List[Tuple[int, int, int, int]] = []
        for ga, gb in split_columns(seg[:, rx0:rx1 + 1], 1):
            xa, xb = rx0 + ga, rx0 + gb
            rows = np.flatnonzero(seg[:, xa:xb + 1].any(axis=1))
            top, bot = int(rows[0]), int(rows[-1])
            if bot - top + 1 <= small and xb - xa + 1 <= small and top >= 0.6 * h:        # a decimal point
                if cur:
                    emit(cur)
                    cur = []
                if boxes:
                    dot_after = len(boxes)
            else:
                cur.append((xa, xb, top, bot))
        if cur:
            emit(cur)
    if dot_after is not None and not (0 < dot_after < len(boxes)):
        dot_after = None                                                                  # (a point at either end is not a decimal point)
    return boxes, dot_after, minus


def deskew(active: np.ndarray, rgb: np.ndarray) -> Tuple[np.ndarray, np.ndarray, int]:
    """The thresholded picture and the colour picture with the slant of italic digits taken out (rows shifted sideways until the vertical strokes line up best): ``(active,
    rgb, margin)`` - both are ``2 * margin`` wider than before, with the row at mid height unmoved. Pictures that are upright already are returned as they are (margin 0)."""
    h, w = active.shape
    if h < 12 or w < 4 or not active.any():
        return active, rgb, 0
    ys = np.arange(h) - (h - 1) / 2.0
    m = int(np.ceil(0.4 * h / 2.0)) + 1

    def shifted(img: np.ndarray, shifts: np.ndarray, fill) -> np.ndarray:
        out = np.empty((h, w + 2 * m) + img.shape[2:], img.dtype)
        for y in range(h):
            out[y] = np.pad(img[y], ((m + shifts[y], m - shifts[y]),) + ((0, 0),) * (img.ndim - 2), mode="edge" if fill else "constant")
        return out

    a = active.astype(np.float32)
    best, best_score = 0.0, -1.0
    base_score = None
    for slope in np.linspace(-0.4, 0.4, 17):
        sh = np.round(slope * ys).astype(int)
        prof = np.zeros(w + 2 * m, np.float32)
        for y in range(h):
            prof[m + sh[y]:m + sh[y] + w] += a[y]
        score = float((prof * prof).sum())
        if abs(slope) < 1e-9:
            base_score = score
        if score > best_score:
            best, best_score = float(slope), score
    if best == 0.0 or base_score is None or best_score < 1.03 * base_score:
        return active, rgb, 0
    sh = np.round(best * ys).astype(int)
    return shifted(active, sh, False), shifted(np.asarray(rgb, dtype=np.float32), sh, True), m


def crop(rgb: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> np.ndarray:
    """The part of the picture a digit model is shown for the glyph in the box: a little taller than the glyph, as wide as a digit picture is for its height (or as the glyph),
    centred on the glyph; the picture's edge is repeated where the crop leaves it."""
    h, w = rgb.shape[:2]
    bh = (y1 - y0 + 1) * 1.15
    bw = max(bh * GLYPH_ASPECT, (x1 - x0 + 1) * 1.15)
    cx, cy = (x0 + x1 + 1) / 2.0, (y0 + y1 + 1) / 2.0
    ya, yb, xa, xb = int(round(cy - bh / 2)), int(round(cy + bh / 2)), int(round(cx - bw / 2)), int(round(cx + bw / 2))
    pad = ((max(0, -ya), max(0, yb - h)), (max(0, -xa), max(0, xb - w)), (0, 0))
    src = np.pad(np.asarray(rgb, dtype=np.float32), pad, mode="edge") if any(a or b for a, b in pad[:2]) else np.asarray(rgb, dtype=np.float32)
    return src[ya + pad[0][0]:yb + pad[0][0], xa + pad[1][0]:xb + pad[1][0]]


class _NeuralCells(Decoder):
    """The shared work of the two decoders; ``digits`` tells which one this is."""
    digits = True
    outputs = (Output("", NUMBER), Output("text", TEXT, label="Digits"))
    default_accumulate = "auto"
    fills_glare = False

    @classmethod
    def availability(cls) -> Tuple[bool, str]:
        if cls.digits:
            return True, ""                                                              # (the built-in model needs numpy only)
        usable = neural.runtimes_available()
        if any(ok for ok, _why in usable.values()):
            return True, ""
        return False, "install onnxruntime (for .onnx models) or ai-edge-litert (for .tflite models)"

    @classmethod
    def check_params(cls, params: dict) -> dict:
        if cls.digits and params["cells"] > 0 and params["decimals"] > params["cells"]:
            raise ParamError(f"{cls.kind}.decimals ({params['decimals']}) cannot be more than the {params['cells']} digits")
        return params

    def _auto(self) -> bool:
        return self.digits and self.params["cells"] == 0

    def _view(self, patch: Patch):
        """``(active, rgb, margin)``: what to look at - the picture itself, or (digits found automatically) with the slant of italic digits taken out."""
        if self._auto():
            return deskew(patch.active, patch.mean_rgb)
        return patch.active, patch.mean_rgb, 0

    def _boxes(self, patch: Patch, active: Optional[np.ndarray] = None):
        """``(boxes, dot_after, minus)`` of this picture: the digits found, or the equal cells."""
        if self._auto():
            return find_glyphs(patch.active if active is None else active)
        h = patch.shape[0]
        return [(x0, 0, x1, h - 1) for x0, x1 in equal_cells(patch.shape[1], self.params["cells"])], None, False

    def decode(self, patch: Patch) -> Reading:
        p = self.params
        if not p["model"] and not self.digits:
            return Reading.invalid("choose the model file (.onnx or .tflite)")
        active, rgb, margin = self._view(patch)
        boxes, dot_after, minus = self._boxes(patch, active)
        if not boxes:
            return Reading(values={"": None, "text": ""}, text="", confidence=0.0, valid=False, message="no digits found: the region is blank or has too little contrast")
        try:
            model = neural.load_model(p["model"])
            kind = p["model_type"] if p["model_type"] != "auto" else neural.guess_type(model.n_out)
            if not kind:
                return Reading.invalid(f"{Path(p['model']).name} gives {model.n_out} values per picture: choose its model type (class11, class100, digit_cont, analog_cont)")
            size = neural.POINTER_SIZE if kind == "analog_cont" or not self.digits else neural.DIGIT_SIZE
            if self._auto():
                crops = [crop(rgb, *b) for b in boxes]
            else:
                crops = [rgb[y0:y1 + 1, x0:x1 + 1] for x0, y0, x1, y1 in boxes]
            scores = model.predict(crops, p["color_order"], p["input_range"], size)
            cells = [neural.interpret(row, kind, p["swap_sincos"]) for row in scores]
        except (neural.ModelError, ValueError) as exc:
            return Reading.invalid(str(exc))
        except Exception as exc:                                                       # (a model that fails on this picture: the region says so)
            return Reading.invalid(f"the model failed: {exc}")
        n = len(cells)
        dec = (n - dot_after) if self._auto() and dot_after is not None else (int(p["decimals"]) if self.digits and not self._auto() else (0 if self.digits else n))
        extra = {"model": Path(p["model"]).name if p["model"] else "built in", "type": kind, "cells": [{"label": c.label, "confidence": round(c.confidence, 3)} for c in cells],
                 "boxes": [[int(b[0]) - margin, int(b[1]), int(b[2] - b[0] + 1), int(b[3] - b[1] + 1)] for b in boxes]}
        unknown = [i for i, c in enumerate(cells) if c.position is None]
        if unknown:
            text = "".join("?" if c.position is None else c.label for c in cells)
            return Reading(values={"": None, "text": text}, text=text, confidence=0.0, valid=False, extra=extra,
                           message=f"{'digit' if len(unknown) == 1 else 'digits'} {', '.join(str(i + 1) for i in unknown)} not recognised (the model says N)")
        positions: List[float] = [float(c.position) for c in cells]                     # type: ignore[arg-type]
        if kind == "class11":
            total = count = float(int("".join(str(int(round(x))) for x in positions)))
        else:
            total = resolve_wheels(positions, p["coupling"])
            count = total if p["interpolate"] else float(round(total))
        digits = f"{int(round(total)) % (10 ** n):0{n}d}"
        text = digits if dec == 0 else (digits[:-dec] or "0") + "." + digits[-dec:]
        sign = -1.0 if minus else 1.0
        text = ("-" if minus else "") + text
        weakest = min(range(n), key=lambda i: cells[i].confidence)
        conf = cells[weakest].confidence
        ok = conf >= p["min_confidence"]
        return Reading(values={"": sign * count / (10 ** dec), "text": text}, text=text, confidence=conf, valid=ok, extra=extra,
                       message="" if ok else f"{'digit' if self.digits else 'pointer'} {weakest + 1} is unclear (the model is {conf * 100:.0f}% sure of {cells[weakest].label})")

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        labels = [c["label"] for c in (reading.extra.get("cells", []) if reading is not None else [])]
        boxes = reading.extra.get("boxes") if reading is not None and reading.extra.get("boxes") else None
        if boxes is None:
            boxes = [[b[0] - self._view(patch)[2], b[1], b[2] - b[0] + 1, b[3] - b[1] + 1] for b in self._boxes(patch, self._view(patch)[0])[0]]
        return [Shape("rect", (float(x), float(y), float(w), float(h)), "#35d07f", labels[i] if i < len(labels) else "") for i, (x, y, w, h) in enumerate(boxes)]


@register_decoder
class NeuralDigits(_NeuralCells):
    kind = "neural_digits"
    label = "Digits (automatic)"
    description = ("Reads digits with nothing to set up or teach: it finds the digits, the decimal point and a minus sign in the region (7-segment, dot matrix, printed, "
                   "on LEDs or LCDs) and recognises each with a neural model that comes with LuxProbe. Set the number of digits to read the wheels of a counter "
                   "instead, or give it a .onnx / .tflite model (e.g. the digit models of AI-on-the-edge-device).")
    params = _params(True)
    digits = True


@register_decoder
class NeuralDials(_NeuralCells):
    kind = "neural_dials"
    label = "Dials (neural model)"
    description = ("The pointer dials of a water, gas or electricity meter (each one tenth of the one before), every pointer read by a neural model you provide "
                   "(.onnx or .tflite, e.g. the analog models of AI-on-the-edge-device) and combined into one number. Nothing to teach.")
    params = _params(False)
    digits = False
