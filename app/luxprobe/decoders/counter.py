"""Mechanical rolling counters (odometers, water / gas / electricity meters): the digit of every wheel, resolved with the carries.

Each wheel window is matched against the *drum*: the taught images of the digits 0-9 laid under each other at the pitch of the wheel (and round
again to 0). The offset at which the window best fits the drum is the wheel's *position* (``digit + how far it has rolled``), so a wheel that is
half-way between two digits, with the end of one and the start of the next in the window, is read as well as one at rest. The positions are
then combined from the lowest wheel up: a wheel that is rolling because the wheels below it are about to carry is read as the digit it is
leaving, so that ``4.7 | 9.7`` is 49.7 and not 40.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from .base import NUMBER, TEXT, Decoder, Output, Param, Patch, Reading, Shape, TeachError, register_decoder
from .glyphs import CELL_H, CELL_W, TemplateSet, cell_canvas, equal_cells

DIGITS = "0123456789"


def resolve_wheels(positions: Sequence[float], coupling: str = "step") -> float:
    """The counter's value in counts from the wheel positions (0..10 each, most significant wheel first); the lowest wheel's fraction is kept
    (round the result for the displayed count). ``coupling`` "step": a wheel only moves while the wheels below it carry (an odometer);
    "continuous": every wheel turns all the time, ``1/10`` as fast as the one below it."""
    pos = [float(x) % 10.0 for x in reversed(positions)]                     # least significant first
    total = pos[0]
    for k in range(1, len(pos)):
        lowfrac = total / (10.0 ** k)                                         # how far the lower wheels have gone, in units of this wheel's digit
        lowfrac = min(max(lowfrac, 0.0), 0.999999)
        carry = lowfrac if coupling == "continuous" else max(0.0, (lowfrac - 0.9) * 10.0)
        digit = int(round(pos[k] - carry)) % 10
        total += digit * 10.0 ** k
    return total


def drum(templates: TemplateSet, pitch_rows: int) -> Optional[np.ndarray]:
    """The taught digits under each other at ``pitch_rows`` apart, ``(10 * pitch_rows, CELL_W)`` (None when a digit has not been taught)."""
    if any(d not in templates.items for d in DIGITS):
        return None
    strip = np.zeros((10 * pitch_rows, CELL_W), np.float32)
    for k, d in enumerate(DIGITS):
        img = templates.items[d][1]
        a = k * pitch_rows
        strip[a:a + CELL_H] = np.maximum(strip[a:a + CELL_H], img[:min(CELL_H, 10 * pitch_rows - a)])
    return strip


def wheel_offsets(strip: np.ndarray, img: np.ndarray) -> np.ndarray:
    """The mean difference between the window ``img`` and the drum seen through a window of the same size at every row offset (the drum is a loop)."""
    rows = strip.shape[0]
    tiled = np.concatenate([strip, strip[:CELL_H]], axis=0)
    wins = np.lib.stride_tricks.sliding_window_view(tiled, CELL_H, axis=0)[:rows]          # (rows, CELL_W, CELL_H)
    return np.abs(wins - img.T[None]).mean(axis=(1, 2))


@register_decoder
class RollingCounter(Decoder):
    kind = "rolling_counter"
    label = "Rolling counter"
    description = ("A mechanical counter with digit wheels (odometer, utility meter). The wheels are read from taught digit images "
                   "and combined with the carries, so wheels caught half-way do not give a wrong reading.")
    params = (
        Param("wheels", "int", 6, "Wheels", "How many digit wheels are in the region (equal width).", min=1, max=16),
        Param("decimals", "int", 0, "Decimals", "How many of the rightmost wheels are decimals (the red wheels of a meter).", min=0, max=8),
        Param("coupling", "choice", "step", "Wheel coupling", "step: a wheel moves only when the wheel below it carries (odometer). "
                                                              "continuous: all wheels turn all the time.", choices=("step", "continuous")),
        Param("pitch", "float", 1.0, "Digit pitch", "Distance between two digits on a wheel, as a share of the region's height. Draw the region just around the wheel windows "
                                                   "(no bezel above or below): then a digit is one region height from the next.", min=0.8, max=2.0, advanced=True),
        Param("interpolate", "bool", False, "Fraction", "Report the position of the lowest wheel between two digits instead of whole counts."),
        Param("accept", "float", 0.2, "Accept below", "A wheel is recognised when it differs from the taught drum by less than this (0..1).",
              min=0.03, max=0.6, advanced=True),
        Param("templates", "json", {}, "Taught digits", "The digits taught with Teach (packed images).", advanced=True),
    )
    outputs = (Output("", NUMBER), Output("text", TEXT, label="Digits"))
    teaches = True
    default_accumulate = "none"
    teach_actions = ({"label": "Teach the digits shown", "hint": {}, "inputs": (Param("text", "text", "", "Digits on the wheels now", "The wheels must be at rest."),)},)

    def __init__(self, **params) -> None:
        super().__init__(**params)
        self._ts = TemplateSet(self.params["templates"], (CELL_H, CELL_W))
        self._pitch = max(CELL_H // 2, int(round(CELL_H * self.params["pitch"])))
        self._strip = drum(self._ts, self._pitch)

    def _cells(self, patch: Patch):
        return equal_cells(patch.shape[1], self.params["wheels"])

    def decode(self, patch: Patch) -> Reading:
        p = self.params
        if not len(self._ts):
            return Reading.invalid("no digits taught yet: show the counter (wheels still) and use Teach with the digits it shows")
        if self._strip is None:
            missing = ", ".join(d for d in DIGITS if d not in self._ts.items)
            return Reading.invalid(f"the digits {missing} have not been seen yet: teach the counter at readings that show every digit 0-9 on some wheel")
        positions: List[float] = []
        confs: List[float] = []
        for x0, x1 in self._cells(patch):
            d = wheel_offsets(self._strip, cell_canvas(patch.active, x0, x1))
            k = int(np.argmin(d))
            positions.append(k / self._pitch)
            confs.append(float(np.clip(1.0 - float(d[k]) / p["accept"], 0.0, 1.0)))
        total = resolve_wheels(positions, p["coupling"])
        count = total if p["interpolate"] else float(round(total))
        digits = f"{int(round(total)) % (10 ** p['wheels']):0{p['wheels']}d}"
        text = digits if p["decimals"] == 0 else digits[:-p["decimals"]] + "." + digits[-p["decimals"]:]
        conf = float(np.mean(confs))
        ok = conf >= 0.4
        return Reading(values={"": count / (10 ** p["decimals"]), "text": text}, text=text, confidence=conf, valid=ok,
                       message="" if ok else f"a wheel is not recognised (confidence {conf:.2f}): teach more digits or adjust the region",
                       extra={"positions": [round(x, 2) for x in positions]})

    def teach(self, patches: Sequence[Patch], **hint: Any) -> Dict[str, Any]:
        """``teach(patches, text="012345")``: with the wheels at rest, learn the digit of every wheel. Teach it at a few readings so that every
        digit 0-9 has been seen on a wheel (the drum is made of all ten)."""
        text = str(hint.get("text", "")).replace(".", "").replace(" ", "")
        p = self.params
        if len(text) != p["wheels"] or not text.isdigit():
            raise TeachError(f"the counter has {p['wheels']} wheels: say its digits, e.g. teach(patches, text={'0' * p['wheels']!r})")
        if not patches:
            raise TeachError("no picture to learn from")
        ts = TemplateSet(p["templates"], (CELL_H, CELL_W))
        for patch in patches:
            for ch, (x0, x1) in zip(text, self._cells(patch)):
                ts.add(ch, cell_canvas(patch.active, x0, x1))
        return {"templates": ts.to_dict()}

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        h = patch.shape[0]
        return [Shape("rect", (float(x0), 0.0, float(x1 - x0 + 1), float(h)), "#35d07f") for x0, x1 in self._cells(patch)]
