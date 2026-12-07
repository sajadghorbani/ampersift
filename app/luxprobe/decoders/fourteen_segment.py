"""14-segment (and 16-segment) alphanumeric displays: model names, messages, status words."""
from __future__ import annotations

from typing import List, Optional

import numpy as np

from .base import NUMBER, TEXT, Decoder, Output, Param, Patch, Reading, Shape, register_decoder
from .segments import DP_LEVEL, SegmentReader, clarity, match_cell, pattern_vectors
from .seven_segment import parse_number

# a b c d e f: the outer ring (top, upper right, lower right, bottom, lower left, upper left); p q: the two halves of the middle bar
# (left, right); h j k m: the diagonals (upper left, upper right, lower left, lower right); i l: the middle bar's vertical (upper, lower)
NAMES = ("a", "b", "c", "d", "e", "f", "p", "q", "h", "i", "j", "k", "l", "m", "dp")
LAYOUT = {
    "a": ((0.20, 0.07), (0.80, 0.07)),
    "b": ((0.90, 0.16), (0.90, 0.44)),
    "c": ((0.90, 0.56), (0.90, 0.84)),
    "d": ((0.20, 0.93), (0.80, 0.93)),
    "e": ((0.10, 0.56), (0.10, 0.84)),
    "f": ((0.10, 0.16), (0.10, 0.44)),
    "p": ((0.18, 0.50), (0.46, 0.50)),
    "q": ((0.54, 0.50), (0.82, 0.50)),
    "h": ((0.22, 0.15), (0.42, 0.42)),
    "i": ((0.50, 0.15), (0.50, 0.43)),
    "j": ((0.78, 0.15), (0.58, 0.42)),
    "k": ((0.22, 0.85), (0.42, 0.58)),
    "l": ((0.50, 0.57), (0.50, 0.85)),
    "m": ((0.78, 0.85), (0.58, 0.58)),
    "dp": ((1.07, 0.95), (1.07, 0.95)),
}
DIGITS = {"0": ["abcdef", "abcdefjk"], "1": ["bc", "bcj"], "2": ["abdepq"], "3": ["abcdq", "abcdpq"], "4": ["bcfpq"], "5": ["acdfpq"],
          "6": ["acdefpq"], "7": ["abc"], "8": ["abcdefpq"], "9": ["abcdfpq"], "-": ["pq"], "+": ["pqil"], "/": ["jk"], "*": ["hijklmpq"],
          "_": ["d"], " ": [""]}
LETTERS = {"A": ["abcefpq"], "B": ["abcdqil"], "C": ["adef"], "D": ["abcdil"], "E": ["adefpq"], "F": ["aefpq"], "G": ["acdefq"],
           "H": ["bcefpq"], "I": ["adil"], "J": ["bcde"], "K": ["efpjm"], "L": ["def"], "M": ["bcefhj"], "N": ["bcefhm"], "P": ["abefpq"],
           "Q": ["abcdefm"], "R": ["abefpqm"], "T": ["ail"], "U": ["bcdef"], "V": ["efjk"], "W": ["bcefkm"], "X": ["hjkm"], "Y": ["hjl"],
           "Z": ["adjk"], "O": ["abcdef"]}
CHARSETS = {"digits": DIGITS, "alnum": {**DIGITS, **LETTERS}}


@register_decoder
class FourteenSegment(Decoder):
    kind = "fourteen_segment"
    label = "14-segment display"
    description = "Letters and digits of a 14-segment (or 16-segment) display: model names, messages, status words."
    params = (
        Param("chars", "int", 8, "Characters", "How many characters are in the region (side by side, equal width).", min=1, max=40),
        Param("charset", "choice", "alnum", "Characters", "Digits and signs only, or the whole alphabet (0 and O, 5 and S look alike: a digit wins).",
              choices=("digits", "alnum")),
        Param("slant", "float", 0.0, "Slant", "Italic displays: how many degrees the characters lean to the right.", min=-30, max=30, unit="deg"),
        Param("pad_x", "float", 0.08, "Margin across", "Empty share of a character cell on each side.", min=0.0, max=0.3, advanced=True),
        Param("pad_y", "float", 0.05, "Margin down", "Empty share of the region's height at top and bottom.", min=0.0, max=0.3, advanced=True),
        Param("lit", "float", 0.5, "Lit above", "A segment is lit when this share of its sample points sees foreground.", min=0.1, max=0.9, advanced=True),
        Param("trim", "bool", True, "Trim blanks", "Remove the blanks at both ends of the text."),
        Param("min_confidence", "float", 0.4, "Minimum confidence", "Readings less certain than this are not valid.", min=0.0, max=1.0, advanced=True),
    )
    outputs = (Output("", TEXT), Output("number", NUMBER, label="Number"))

    def __init__(self, **params) -> None:
        super().__init__(**params)
        p = self.params
        self._reader = SegmentReader(LAYOUT, p["chars"], p["slant"], p["pad_x"], p["pad_y"])
        self._chars, self._patterns = pattern_vectors(CHARSETS[p["charset"]], NAMES[:14])

    def decode(self, patch: Patch) -> Reading:
        p = self.params
        scores = self._reader.scores(patch.active)
        out: List[str] = []
        margins: List[float] = []
        clar: List[float] = []
        for c in range(p["chars"]):
            ch, cost, second = match_cell(scores[c, :14], self._chars, self._patterns, prefer="0123456789-+")
            dp = bool(scores[c, 14] >= DP_LEVEL)
            out.append(ch + ("." if dp else ""))
            margins.append(min(1.0, (second - cost) / 1.5))
            clar.append(clarity(scores[c, :14]))
        text = "".join(out)
        if p["trim"]:
            text = text.strip()
        conf = float(np.mean(clar)) * (0.5 + 0.5 * float(np.mean(margins)))
        if not text.replace(".", "").strip():
            return Reading(values={"": "", "number": None}, text="", confidence=0.0, valid=False, message="the display is blank")
        ok = conf >= p["min_confidence"]
        return Reading(values={"": text, "number": parse_number(text)}, text=text, confidence=conf, valid=ok,
                       message="" if ok else f"the segments are unclear (confidence {conf:.2f})", extra={"scores": scores.round(2).tolist()})

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        h, w = patch.shape
        return self._reader.shapes(w, h, self._reader.scores(patch.active), self.params["lit"])
