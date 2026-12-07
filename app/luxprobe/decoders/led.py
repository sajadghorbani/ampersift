"""Status LEDs: on / off / blinking, the colour, how bright, how fast it blinks."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .. import imageops
from .base import ENUM, NUMBER, TEXT, Decoder, Output, Param, Patch, Reading, Shape, TeachError, register_decoder

STATES = ("off", "on", "blink")
PALETTE = {"red": 0.0, "orange": 25.0, "yellow": 55.0, "green": 120.0, "cyan": 180.0, "blue": 225.0, "purple": 280.0, "pink": 330.0}
WHITE_SATURATION = 0.2


def _split(shape: Tuple[int, int]) -> Tuple[Tuple[slice, slice], np.ndarray]:
    """The central part of a region (the lamp) and a mask of its border (the surroundings the lamp is compared with)."""
    h, w = shape
    cy0, cy1, cx0, cx1 = int(h * 0.25), max(int(h * 0.25) + 1, int(h * 0.75)), int(w * 0.25), max(int(w * 0.25) + 1, int(w * 0.75))
    ring = np.ones(shape, bool)
    iy0, iy1, ix0, ix1 = int(h * 0.1), max(int(h * 0.1) + 1, int(h * 0.9)), int(w * 0.1), max(int(w * 0.1) + 1, int(w * 0.9))
    ring[iy0:iy1, ix0:ix1] = False
    return (slice(cy0, cy1), slice(cx0, cx1)), ring


def lamp_level(gray: np.ndarray) -> float:
    """How much brighter the lamp (the 90th percentile of the centre) is than its surroundings (the median of the border), 0..1 of full scale."""
    centre, ring = _split(gray.shape[:2])
    surround = float(np.median(gray[ring])) if ring.any() else float(np.median(gray))
    return (float(np.percentile(gray[centre], 90)) - surround) / 255.0


def lamp_colour(rgb: np.ndarray) -> Tuple[float, float]:
    """``(hue in degrees, saturation)`` of the lit part of the lamp (the pixels near the brightest ones, weighted by saturation x value)."""
    centre, _ring = _split(rgb.shape[:2])
    h, s, v = imageops.rgb_to_hsv(rgb[centre])
    if v.size == 0:
        return 0.0, 0.0
    sel = v >= max(0.35, 0.7 * float(v.max()))
    if not sel.any():                                                     # (a lamp that is dark now: the colour of its brightest part)
        sel = v >= 0.9 * float(v.max())
    wgt = (s * v)[sel] + 1e-6
    ang = np.radians(h[sel])
    hue = math.degrees(math.atan2(float((np.sin(ang) * wgt).sum()), float((np.cos(ang) * wgt).sum()))) % 360.0
    return hue, float(np.average(s[sel], weights=wgt))


def nearest_colour(hue: float, saturation: float, palette: Dict[str, float]) -> str:
    if saturation < WHITE_SATURATION:
        return "white"
    best, dist = "", 1e9
    for name, h in palette.items():
        d = abs((hue - h + 180.0) % 360.0 - 180.0)
        if d < dist:
            best, dist = name, d
    return best


@register_decoder
class Led(Decoder):
    kind = "led"
    label = "Status LED"
    description = "A lamp: off, on or blinking, its colour, brightness and blink rate. Draw the region around the lamp with a little margin."
    params = (
        Param("contrast", "float", 0.15, "On above", "The lamp is on when it is this much brighter than its surroundings (0..1 of full scale). "
                                                    "Teaching the off and on states replaces this.", min=0.02, max=0.9),
        Param("detect_blink", "bool", True, "Detect blinking", "Report a lamp that switches on and off as ``blink`` (needs the window below)."),
        Param("blink_window", "float", 3.0, "Blink window", "How many seconds the last readings are looked at for switching.", min=0.5, max=30.0, unit="s"),
        Param("level_off", "float", -1.0, "Off level", "Brightness measure taught for the lamp off (-1: not taught).", min=-1.0, max=1.0, advanced=True),
        Param("level_on", "float", -1.0, "On level", "Brightness measure taught for the lamp on (-1: not taught).", min=-1.0, max=1.0, advanced=True),
        Param("palette", "json", {}, "Colours", "Colour names taught with their hue (degrees); the built-in names are used when empty.", advanced=True),
    )
    outputs = (Output("", ENUM, choices=STATES), Output("color", TEXT, label="Colour"), Output("blink_hz", NUMBER, "Hz", label="Blink rate"),
               Output("level", NUMBER, label="Brightness"))
    needs_history = True
    teaches = True
    teach_actions = ({"label": "Lamp is ON now", "hint": {"state": "on"}, "inputs": (Param("color", "text", "", "Colour name (optional)", "Name the colour the lamp shows, e.g. green."),)},
                     {"label": "Lamp is OFF now", "hint": {"state": "off"}})
    default_accumulate = "none"
    fills_glare = False                                     # (a lamp's overexposed core is white and must stay)

    def history_level(self, rgb: np.ndarray, gray: np.ndarray) -> float:
        return lamp_level(gray)

    def _threshold(self) -> Tuple[float, float]:
        """``(threshold, half span)`` of the brightness measure: halfway between the taught states, else the contrast setting."""
        p = self.params
        if p["level_on"] > -1.0 and p["level_off"] > -1.0 and p["level_on"] > p["level_off"]:
            return (p["level_on"] + p["level_off"]) / 2.0, (p["level_on"] - p["level_off"]) / 2.0
        return p["contrast"], p["contrast"]

    def _palette(self) -> Dict[str, float]:
        pal = {str(k): float(v) for k, v in (self.params.get("palette") or {}).items()}
        return pal or PALETTE

    def decode(self, patch: Patch) -> Reading:
        p = self.params
        thr, half = self._threshold()
        level_now = lamp_level(patch.gray)
        hist = patch.history
        t, lv = hist.t, hist.level
        state, hz, conf = "on" if level_now > thr else "off", 0.0, 0.0
        blink = False
        if p["detect_blink"] and len(t) >= 6 and (t[-1] - t[0]) >= 0.75 * p["blink_window"]:
            sel = t >= t[-1] - p["blink_window"]
            tt, ll = t[sel], lv[sel]
            if len(tt) >= 6 and (ll.max() - ll.min()) > half * 0.8 and ll.max() > thr > ll.min():
                on = ll > thr
                flips = int(np.count_nonzero(on[1:] != on[:-1]))
                if flips >= 2:
                    blink = True
                    hz = flips / 2.0 / max(tt[-1] - tt[0], 1e-6)
        if blink:
            state = "blink"
            conf = min(1.0, 0.5 + 0.1 * flips)
        else:
            last = lv[-3:] if len(lv) else np.array([level_now])
            state = "on" if float(np.median(last)) > thr else "off"
            conf = float(np.clip(abs(level_now - thr) / max(half, 0.05), 0.0, 1.0))
            conf = max(conf, 0.3) if abs(level_now - thr) > 0.02 else conf
        colour = ""
        if state != "off":
            hue, sat = lamp_colour(patch.mean_rgb if state == "blink" else patch.rgb)
            colour = nearest_colour(hue, sat, self._palette())
        norm = float(np.clip((level_now - (thr - half)) / (2 * half), 0.0, 1.0)) if half > 0 else 0.0
        return Reading(values={"": state, "color": colour, "blink_hz": round(hz, 3), "level": round(norm, 3)}, text=state.upper(),
                       confidence=conf, valid=conf >= 0.2, message="" if conf >= 0.2 else "the lamp is neither clearly on nor off",
                       extra={"measure": round(level_now, 4), "threshold": round(thr, 4)})

    def teach(self, patches: Sequence[Patch], **hint: Any) -> Dict[str, Any]:
        """``teach(patches, state="on", color="green")`` / ``state="off"``: learn the lamp's brightness in that state (and the hue of
        its colour, under the name ``color``). Show the lamp in each state, once each."""
        state = str(hint.get("state", "")).lower()
        if state not in ("on", "off"):
            raise TeachError("say which state the lamp is in: teach(patches, state='on') or state='off'")
        if not patches:
            raise TeachError("no picture to learn from")
        level = float(np.median([lamp_level(p.gray) for p in patches]))
        out: Dict[str, Any] = {"level_on" if state == "on" else "level_off": round(level, 4)}
        colour = str(hint.get("color", "")).strip()
        if colour:
            if state != "on":
                raise TeachError("a colour can only be taught with the lamp on")
            hues = [lamp_colour(p.rgb) for p in patches]
            pal = dict(self.params.get("palette") or {})
            ang = np.radians([h for h, _s in hues])
            pal[colour] = round(math.degrees(math.atan2(float(np.sin(ang).mean()), float(np.cos(ang).mean()))) % 360.0, 1)
            out["palette"] = pal
        return out

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        h, w = patch.shape
        return [Shape("rect", (w * 0.25, h * 0.25, w * 0.5, h * 0.5), "#35d07f", "lamp"), Shape("rect", (w * 0.1, h * 0.1, w * 0.8, h * 0.8), "#6f7a99", "surroundings")]
