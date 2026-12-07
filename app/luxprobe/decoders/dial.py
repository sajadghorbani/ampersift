"""Analog dials, pressure gauges and needle meters: the needle's angle and the value it points to."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .base import NUMBER, Decoder, Output, Param, ParamError, Patch, Reading, Shape, TeachError, register_decoder
from .radial import centroid_angle, direction, needle_image, plateau, polar_samples, run_lengths

STEP_DEG = 0.5


def value_at(angle: float, p: Dict[str, Any]) -> float:
    """The value a needle at ``angle`` shows: through the taught marks (piecewise linear) when there are any, else the end stops (linear or log)."""
    pts = sorted((float(a), float(v)) for a, v in (p.get("points") or []))
    if len(pts) >= 2:
        xs, ys = zip(*pts)
        if len(pts) == 2 or angle < xs[0] or angle > xs[-1]:                # beyond the marks: continue the first / last stretch
            i = 0 if angle <= xs[0] else len(xs) - 2 if angle >= xs[-1] else 0
            return float(ys[i] + (angle - xs[i]) * (ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]))
        return float(np.interp(angle, xs, ys))
    f = (angle - p["min_angle"]) / (p["max_angle"] - p["min_angle"])
    if p["scale"] == "log":
        return float(p["min_value"] * (p["max_value"] / p["min_value"]) ** f)
    return float(p["min_value"] + f * (p["max_value"] - p["min_value"]))


def measure_needle(patch: Patch, centre: Sequence[float], radius: float, inner: float, a0: float, a1: float,
                   min_length: float) -> Optional[Dict[str, float]]:
    """Find the needle in a patch: ``{"angle", "length", "second"}`` (angle in degrees clockwise from up, length 0..1 of the scanned
    radius, the length of the next best needle-like line elsewhere) or None when nothing line-like starts at the centre."""
    h, w = patch.shape
    cx, cy = centre[0] * w, centre[1] * h
    r_out = radius * min(w, h) / 2.0
    r_in = max(1.0, inner * r_out)
    if r_out - r_in < 4:
        return None
    n_r = int(max(8, r_out - r_in))
    radii = np.linspace(r_in, r_out, n_r)
    angles = np.arange(a0, a1 + STEP_DEG / 2, STEP_DEG)
    on = polar_samples(needle_image(patch.signal), cx, cy, radii, angles) >= 0.35
    length = run_lengths(on, gap=max(1, n_r // 30)).astype(np.float64) / n_r
    k = int(np.argmax(length))
    if length[k] < min_length:
        return None
    lo, hi = plateau(length, k)
    angle = centroid_angle(angles, length, lo, hi)
    far = np.abs(angles - angle) >= 15.0
    second = float(length[far].max()) if far.any() else 0.0
    return {"angle": angle, "length": float(length[k]), "second": second}


@register_decoder
class Dial(Decoder):
    kind = "dial"
    label = "Analog dial / gauge"
    description = ("A needle over a scale (pressure gauge, voltmeter, thermometer dial). The needle is found as the line that starts at the centre; "
                   "its angle is turned into a value by the end stops or by taught marks.")
    params = (
        Param("min_angle", "float", -135.0, "Angle at minimum", "Needle angle at the lowest value, degrees clockwise from straight up.", min=-720, max=720, unit="deg"),
        Param("max_angle", "float", 135.0, "Angle at maximum", "Needle angle at the highest value (more than at the minimum).", min=-720, max=720, unit="deg"),
        Param("min_value", "float", 0.0, "Value at minimum"),
        Param("max_value", "float", 100.0, "Value at maximum"),
        Param("scale", "choice", "linear", "Scale", "A logarithmic scale needs positive end values.", choices=("linear", "log")),
        Param("center", "point", [0.5, 0.5], "Centre", "The needle's pivot, in 0..1 of the region."),
        Param("radius", "float", 0.92, "Needle length", "How far out the needle is looked for, share of half the region's smaller side.", min=0.2, max=1.5),
        Param("inner", "float", 0.15, "Skip hub", "Share of the needle length near the pivot that is skipped (the hub cap).", min=0.0, max=0.6, advanced=True),
        Param("margin", "float", 8.0, "Margin", "Degrees beyond the end stops that are still looked at.", min=0.0, max=60.0, unit="deg", advanced=True),
        Param("min_length", "float", 0.4, "Shortest needle", "A line shorter than this share of the needle length is not a needle.", min=0.1, max=0.95, advanced=True),
        Param("points", "json", [], "Marks", "Taught (angle, value) pairs for a scale that is not linear; replaces the end stops.", advanced=True),
    )
    outputs = (Output("", NUMBER), Output("angle", NUMBER, "deg", label="Needle angle"))
    teaches = True
    teach_actions = ({"label": "Needle is at the minimum", "hint": {"point": "min"}}, {"label": "Needle is at the maximum", "hint": {"point": "max"}},
                     {"label": "Add a mark", "hint": {"point": "mark"}, "inputs": (Param("value", "float", 0.0, "Value at the needle"),)})
    default_accumulate = "none"

    @classmethod
    def check_params(cls, p: Dict[str, Any]) -> Dict[str, Any]:
        if p["max_angle"] <= p["min_angle"]:
            raise ParamError("dial.max_angle must be more than min_angle (angles run clockwise from straight up)")
        if p["max_angle"] - p["min_angle"] > 360.0:
            raise ParamError("dial: the scale cannot span more than 360 degrees")
        if p["scale"] == "log" and (p["min_value"] <= 0 or p["max_value"] <= 0):
            raise ParamError("dial: a logarithmic scale needs positive min_value and max_value")
        if p["max_value"] == p["min_value"] and not p["points"]:
            raise ParamError("dial: min_value and max_value must differ")
        if p["points"]:
            try:
                p["points"] = [[float(a), float(v)] for a, v in p["points"]]
            except (TypeError, ValueError):
                raise ParamError("dial.points must be a list of [angle, value] pairs") from None
            if len({a for a, _v in p["points"]}) != len(p["points"]):
                raise ParamError("dial.points has two marks at the same angle")
        return p

    def _scan_range(self) -> Tuple[float, float]:
        p = self.params
        return p["min_angle"] - p["margin"], p["max_angle"] + p["margin"]

    def decode(self, patch: Patch) -> Reading:
        p = self.params
        a0, a1 = self._scan_range()
        m = measure_needle(patch, p["center"], p["radius"], p["inner"], a0, a1, p["min_length"])
        if m is None:
            return Reading.invalid("no needle found: nothing line-like starts at the centre (check the centre and the region)")
        value = value_at(m["angle"], p)
        conf = float(np.clip(m["length"], 0, 1)) * (1.0 - 0.6 * min(1.0, m["second"] / max(m["length"], 1e-6)))
        return Reading(values={"": value, "angle": round(m["angle"], 2)}, text=f"{value:.4g}", confidence=conf, valid=conf >= 0.25,
                       message="" if conf >= 0.25 else "the needle is unclear (another line is as long)", extra={"length": round(m["length"], 3)})

    def teach(self, patches: Sequence[Patch], **hint: Any) -> Dict[str, Any]:
        """``teach(patches, point="min")`` / ``point="max"``: take the needle's angle now as the end stop; ``point="mark", value=5.0``: add a
        mark of a known value (for a scale that is not linear). Put the needle on the mark first."""
        point = str(hint.get("point", ""))
        if point not in ("min", "max", "mark"):
            raise TeachError("say what the needle shows: teach(patches, point='min'), 'max' or 'mark' with value=")
        if not patches:
            raise TeachError("no picture to learn from")
        p = self.params
        angles = []
        for pt in patches:
            m = measure_needle(pt, p["center"], p["radius"], p["inner"], -180.0, 180.0, p["min_length"])
            if m is not None:
                angles.append(m["angle"])
        if not angles:
            raise TeachError("no needle found: check the centre of the dial and that the region covers it")
        ang = math.degrees(math.atan2(float(np.mean(np.sin(np.radians(angles)))), float(np.mean(np.cos(np.radians(angles))))))
        ang = round(ang, 2)
        if point == "min":
            while ang >= p["max_angle"]:
                ang -= 360.0
            return {"min_angle": ang}
        if point == "max":
            while ang <= p["min_angle"]:
                ang += 360.0
            return {"max_angle": ang}
        if "value" not in hint:
            raise TeachError("a mark needs the value the needle shows: teach(patches, point='mark', value=...)")
        while ang < p["min_angle"] - p["margin"]:
            ang += 360.0
        while ang > p["max_angle"] + p["margin"]:
            ang -= 360.0
        pts = [pr for pr in (p["points"] or []) if abs(pr[0] - ang) > 1.0]
        pts.append([ang, float(hint["value"])])
        return {"points": sorted(pts)}

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        p = self.params
        h, w = patch.shape
        cx, cy = p["center"][0] * w, p["center"][1] * h
        r = p["radius"] * min(w, h) / 2.0
        out = [Shape("circle", (cx, cy, 3.0), "#ffd23f")]
        for a, col in ((p["min_angle"], "#3b8bff"), (p["max_angle"], "#ff9f43")):
            dx, dy = direction(a)
            out.append(Shape("line", (cx + float(dx) * r * 0.6, cy + float(dy) * r * 0.6, cx + float(dx) * r, cy + float(dy) * r), col))
        if reading is not None and "angle" in reading.values:
            dx, dy = direction(reading.values["angle"])
            out.append(Shape("line", (cx, cy, cx + float(dx) * r, cy + float(dy) * r), "#35d07f", "needle"))
        return out
