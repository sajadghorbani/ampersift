"""7-segment displays: multimeters, power supplies, thermostats, scales, clocks."""
from __future__ import annotations

from typing import List, Optional

import numpy as np

from .base import NUMBER, TEXT, Decoder, Output, Param, Patch, Reading, Shape, register_decoder
from .segments import DP_LEVEL, SegmentReader, clarity, match_cell, pattern_vectors

NAMES = ("a", "b", "c", "d", "e", "f", "g", "dp")
LAYOUT = {
    "a": ((0.22, 0.07), (0.78, 0.07)),
    "b": ((0.90, 0.16), (0.90, 0.44)),
    "c": ((0.90, 0.56), (0.90, 0.84)),
    "d": ((0.22, 0.93), (0.78, 0.93)),
    "e": ((0.10, 0.56), (0.10, 0.84)),
    "f": ((0.10, 0.16), (0.10, 0.44)),
    "g": ((0.22, 0.50), (0.78, 0.50)),
    "dp": ((1.07, 0.95), (1.07, 0.95)),                 # the decimal point, right of the character body
}
DIGITS = {"0": ["abcdef"], "1": ["bc"], "2": ["abdeg"], "3": ["abcdg"], "4": ["bcfg"], "5": ["acdfg"], "6": ["acdefg"],
          "7": ["abc"], "8": ["abcdefg"], "9": ["abcdfg"], "-": ["g"], " ": [""]}
VARIANTS = {"6": ["acdefg", "cdefg"], "7": ["abc", "abcf"], "9": ["abcdfg", "abcfg"]}          # (displays that leave a segment out of 6, 7 and 9: not with the letters, where 6 without a top is a b)
HEX = {"A": ["abcefg"], "b": ["cdefg"], "C": ["adef"], "d": ["bcdeg"], "E": ["adefg"], "F": ["aefg"]}
LETTERS = {"c": ["deg"], "H": ["bcefg"], "h": ["cefg"], "I": ["ef"], "J": ["bcde"], "L": ["def"], "n": ["ceg"], "o": ["cdeg"],
           "P": ["abefg"], "r": ["eg"], "t": ["defg"], "U": ["bcdef"], "u": ["cde"], "y": ["bcdfg"], "_": ["d"], "=": ["dg"], "°": ["abfg"]}
CHARSETS = {"digits": {**DIGITS, **VARIANTS}, "hex": {**DIGITS, **HEX}, "all": {**DIGITS, **HEX, **LETTERS}}


def parse_number(text: str) -> Optional[float]:
    """The number a display text shows (``" -12.5"`` -> -12.5), None when it is not one (``"Err"``, a blank)."""
    t = text.replace(" ", "")
    if not t or t in ("-", ".", "-."):
        return None
    try:
        return float(t)
    except ValueError:
        return None


@register_decoder
class SevenSegment(Decoder):
    kind = "seven_segment"
    label = "7-segment display"
    description = "Digits of a 7-segment display (multimeter, power supply, thermostat, scale). Reads the decimal points or a fixed number of decimals."
    params = (
        Param("digits", "int", 4, "Digits", "How many characters are in the region (side by side, equal width).", min=1, max=24),
        Param("decimals", "int", -1, "Decimals", "-1 reads the decimal points; 0 or more puts the point that many digits from the right "
                                               "(for displays whose point is not lit or not wired).", min=-1, max=12),
        Param("charset", "choice", "digits", "Characters", "Digits and minus only, or also A b C d E F, or also h n o r t u y ...",
              choices=("digits", "hex", "all")),
        Param("slant", "float", 0.0, "Slant", "Italic displays: how many degrees the characters lean to the right.", min=-30, max=30, unit="deg"),
        Param("pad_x", "float", 0.08, "Margin across", "Empty share of a character cell on each side.", min=0.0, max=0.3, advanced=True),
        Param("pad_y", "float", 0.05, "Margin down", "Empty share of the region's height at top and bottom.", min=0.0, max=0.3, advanced=True),
        Param("lit", "float", 0.5, "Lit above", "A segment is lit when this share of its sample points sees foreground.", min=0.1, max=0.9, advanced=True),
        Param("min_confidence", "float", 0.4, "Minimum confidence", "Readings less certain than this are not valid.", min=0.0, max=1.0, advanced=True),
    )
    outputs = (Output("", NUMBER), Output("text", TEXT, label="Text"))

    def __init__(self, **params) -> None:
        super().__init__(**params)
        p = self.params
        self._reader = SegmentReader(LAYOUT, p["digits"], p["slant"], p["pad_x"], p["pad_y"])
        self._allowed = CHARSETS[p["charset"]]
        self._chars, self._patterns = pattern_vectors(self._allowed, NAMES[:7])

    def _scores(self, patch: Patch) -> np.ndarray:
        return self._reader.scores(patch.active)

    def decode(self, patch: Patch) -> Reading:
        p = self.params
        scores = self._scores(patch)
        chars: List[str] = []
        margins: List[float] = []
        clar: List[float] = []
        dps: List[bool] = []
        for c in range(p["digits"]):
            ch, cost, second = match_cell(scores[c, :7], self._chars, self._patterns, prefer="0123456789-")
            chars.append(ch)
            margins.append(min(1.0, (second - cost) / 1.5))
            clar.append(clarity(scores[c, :7]))
            dps.append(bool(scores[c, 7] >= DP_LEVEL))
        if p["decimals"] >= 0:
            body = "".join(chars)
            k = len(body) - p["decimals"]
            text = body if p["decimals"] == 0 else body[:k] + "." + body[k:]
        else:
            text = "".join(ch + ("." if dp else "") for ch, dp in zip(chars, dps))
        conf = float(np.mean(clar)) * (0.5 + 0.5 * float(np.mean(margins)))
        shown = text.strip()
        if not shown.replace(".", ""):
            return Reading(values={"": None, "text": ""}, text="", confidence=0.0, valid=False, message="the display is blank",
                           extra={"scores": scores.round(2).tolist()})
        number = parse_number(text)
        ok = conf >= p["min_confidence"]
        msg = "" if ok else f"the segments are unclear (confidence {conf:.2f})"
        if ok and number is None:
            ok, msg = False, f"{shown!r} is not a number"
        return Reading(values={"": number, "text": text}, text=text, confidence=conf, valid=ok, message=msg,
                       extra={"scores": scores.round(2).tolist()})

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        h, w = patch.shape
        return self._reader.shapes(w, h, self._scores(patch), self.params["lit"])
