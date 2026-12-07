"""Analog clocks: the time from the angles of the hour, minute and (optionally) second hands."""
from __future__ import annotations

import itertools
import math
from typing import List, Optional, Tuple

import numpy as np

from .base import NUMBER, TEXT, Decoder, Output, Param, Patch, Reading, Shape, register_decoder
from .radial import direction, find_hands, needle_image, polar_samples, run_lengths

STEP_DEG = 0.5


def time_from_hands(hour_deg: float, minute_deg: float, second_deg: Optional[float]) -> Tuple[int, int, float, float]:
    """``(hour 0..11, minute, second, error in degrees)`` from the hand angles: the minute hand's and the hour hand's angles are used
    to correct each other (a minute hand at 14.7 minutes with the second hand at 40 s is minute 14; the hour hand at 150 degrees with
    the minute hand at 0 is 5 o'clock). ``error`` is how far the hour hand is from where the time says it must be."""
    def wrap(a: float) -> float:
        a = a % 360.0
        return 0.0 if a > 359.95 else a                                       # (a hand at 12 o'clock is 0, not 359.99)
    hour_deg, minute_deg = wrap(hour_deg), wrap(minute_deg)
    minute_f = minute_deg / 6.0
    if second_deg is None:
        second = 0.0
        minute = int(math.floor(minute_f + 0.3)) % 60
    else:
        second = wrap(second_deg) / 6.0
        minute = int(round(minute_f - second / 60.0)) % 60
    h_est = (hour_deg - 0.5 * (minute + second / 60.0)) / 30.0
    hour = int(round(h_est)) % 12
    err = abs(((hour_deg - (30.0 * hour + 0.5 * (minute + second / 60.0))) + 180.0) % 360.0 - 180.0)
    return hour, minute, second, err


@register_decoder
class Clock(Decoder):
    kind = "clock"
    label = "Analog clock"
    description = ("The time on an analog clock face. The hands are the line-like shapes that start at the centre: the shortest is the hour hand, "
                   "the longest the minute hand (with a second hand: the thinnest of the long ones).")
    params = (
        Param("center", "point", [0.5, 0.5], "Centre", "The pivot of the hands, in 0..1 of the region."),
        Param("radius", "float", 0.95, "Hand length", "How far out the hands are looked for, share of half the region's smaller side.", min=0.2, max=1.5),
        Param("inner", "float", 0.08, "Skip hub", "Share of the radius near the pivot that is skipped.", min=0.0, max=0.5, advanced=True),
        Param("seconds", "bool", False, "Second hand", "The clock has a second hand."),
        Param("rotation", "float", 0.0, "Rotation", "Degrees the clock face is turned clockwise (12 o'clock is not at the top).", min=-180, max=180, unit="deg"),
        Param("min_length", "float", 0.25, "Shortest hand", "A line shorter than this share of the radius is not a hand.", min=0.1, max=0.9, advanced=True),
    )
    outputs = (Output("", TEXT), Output("seconds", NUMBER, "s", label="Seconds since 12:00:00"))
    default_accumulate = "none"

    def _hands(self, patch: Patch) -> List[Tuple[float, float, float]]:
        p = self.params
        h, w = patch.shape
        cx, cy = p["center"][0] * w, p["center"][1] * h
        r_out = p["radius"] * min(w, h) / 2.0
        r_in = max(1.0, p["inner"] * r_out)
        if r_out - r_in < 6:
            return []
        n_r = int(max(8, r_out - r_in))
        radii = np.linspace(r_in, r_out, n_r)
        angles = np.arange(0.0, 360.0, STEP_DEG)
        on = polar_samples(needle_image(patch.signal), cx, cy, radii, angles + p["rotation"]) >= 0.35
        length = run_lengths(on, gap=max(1, n_r // 30)).astype(np.float64) / n_r
        return find_hands(angles, length, p["min_length"])

    def decode(self, patch: Patch) -> Reading:
        p = self.params
        hands = self._hands(patch)
        need = 3 if p["seconds"] else 2
        if not hands:
            return Reading.invalid("no hands found: nothing line-like starts at the centre (check the centre and the region)")
        if len(hands) >= need:
            by_len = sorted(hands[:need], key=lambda t: -t[1])                  # the longest ones
            if p["seconds"]:
                long_two = by_len[:2]
                hour = by_len[2]
                second = min(long_two, key=lambda t: t[2])                       # the thinner of the two long hands
                minute = next(h for h in long_two if h is not second)
            else:
                minute, hour = by_len[0], by_len[1]
                second = None
        else:                                                                    # hands on top of each other (12:00:00, 6:32 ...): try who covers whom
            best = None                                                          # (a stretch where hands overlap is as long as the longest and as thick as the thickest)
            widest = max(h[2] for h in hands)
            for pick in itertools.product(range(len(hands)), repeat=need):
                if len(set(pick)) < len(hands):
                    continue
                hh, mm = hands[pick[0]], hands[pick[1]]
                ss = hands[pick[2]] if p["seconds"] else None
                err_i = time_from_hands(hh[0], mm[0], None if ss is None else ss[0])[3]
                cost = err_i + (0.0 if hh[2] >= 0.8 * widest else 10.0)         # (the hour hand is the thickest: its stretch is the widest)
                if ss is not None and ss[1] < max(h[1] for h in hands) - 1e-9:
                    cost += 3.0                                                  # (the second hand is the longest: a tie-break between readings that agree about as well)
                if best is None or cost < best[0]:
                    best = (cost, hh, mm, ss)
            assert best is not None
            _cost, hour, minute, second = best
        h12, minute_i, sec, err = time_from_hands(hour[0], minute[0], None if second is None else second[0])
        text = f"{h12 if h12 else 12:02d}:{minute_i:02d}" + (f":{min(59, int(sec + 0.5)):02d}" if second is not None else "")
        seconds = h12 * 3600 + minute_i * 60 + sec
        conf = float(min(1.0, min(h[1] for h in hands) / 0.5 + 0.3)) * (1.0 if err <= 6.0 else max(0.0, 1.0 - (err - 6.0) / 20.0))
        return Reading(values={"": text, "seconds": float(seconds)}, text=text, confidence=conf, valid=conf >= 0.3,
                       message="" if conf >= 0.3 else f"the hands do not agree (the hour hand is {err:.0f} degrees off)",
                       extra={"hour_angle": round(hour[0], 1), "minute_angle": round(minute[0], 1),
                              "second_angle": None if second is None else round(second[0], 1), "hour_error": round(err, 1)})

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        p = self.params
        h, w = patch.shape
        cx, cy = p["center"][0] * w, p["center"][1] * h
        r = p["radius"] * min(w, h) / 2.0
        out = [Shape("circle", (cx, cy, 3.0), "#ffd23f")]
        if reading is not None:
            for key, col in (("hour_angle", "#ff9f43"), ("minute_angle", "#35d07f"), ("second_angle", "#3b8bff")):
                a = reading.extra.get(key)
                if a is not None:
                    dx, dy = direction(a + p["rotation"])
                    out.append(Shape("line", (cx, cy, cx + float(dx) * r, cy + float(dy) * r), col))
        return out
