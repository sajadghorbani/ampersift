"""Plot axes: wall-clock time axis (ticks on real clock boundaries) and current axis with units."""
from __future__ import annotations

import math
from typing import List

import pyqtgraph as pg

from ..core.clock import wall_text
from ..core.units import format_quantity

_STEPS = [0.0001, 0.0002, 0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60,
          120, 300, 600, 900, 1800, 3600, 7200, 21600, 43200, 86400]


def _style_axis(ax) -> None:
    from PyQt6 import QtGui
    f = QtGui.QFont("Segoe UI")
    f.setPointSizeF(8.5)
    ax.setStyle(tickFont=f, tickTextOffset=6)
    ax.setTextPen(pg.mkPen("#8da2c4"))
    ax.setPen(pg.mkPen("#2b4a82"))


class TimeAxis(pg.AxisItem):
    """Bottom axis for session-seconds data.

    ``mode == "wall"``: labels are local wall-clock times (``10:23:15``, ``10:23:15.250`` when zoomed in)
    with ticks on round clock values.  ``mode == "session"``: plain seconds since the session started.
    """

    def __init__(self, orientation: str = "bottom") -> None:
        super().__init__(orientation)
        self.mode = "wall"
        self.wall0 = 0.0          # wall-clock seconds (epoch) at session time 0
        self.enableAutoSIPrefix(False)
        _style_axis(self)

    def set_clock(self, mode: str, wall0_s: float) -> None:
        if mode != self.mode or abs(wall0_s - self.wall0) > 1e-6:
            self.mode, self.wall0 = mode, float(wall0_s)
            self.picture = None
            self.update()

    def tickValues(self, minVal, maxVal, size):
        if self.mode != "wall":
            return super().tickValues(minVal, maxVal, size)
        span = maxVal - minVal
        if span <= 0 or not math.isfinite(span):
            return []
        raw = span / max(2.0, size / 95.0)
        step = next((s for s in _STEPS if s >= raw), _STEPS[-1])
        first = math.ceil((minVal + self.wall0) / step) * step
        n = int((maxVal + self.wall0 - first) / step) + 1
        if n <= 0 or n > 400:
            return []
        vals = [first + i * step - self.wall0 for i in range(n)]
        return [(step, vals)]

    def tickStrings(self, values, scale, spacing):
        if self.mode != "wall":
            return super().tickStrings(values, scale, spacing)
        out: List[str] = []
        for v in values:
            w = v + self.wall0
            if not math.isfinite(w):
                out.append("")
                continue
            digits = 0
            if spacing < 1.0:
                digits = 1 if spacing >= 0.1 else 2 if spacing >= 0.01 else 3 if spacing >= 0.001 else 4
            out.append(wall_text(w, "%H:%M:%S", digits))
        return out


class CurrentAxis(pg.AxisItem):
    """Left axis: ticks carry units ("40 µA") and switch µA↔mA with the visible range; log mode shows decades."""

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.log_mode = False
        self.enableAutoSIPrefix(False)
        _style_axis(self)

    def tickStrings(self, values, scale, spacing):
        if self.log_mode:
            # clamp: for one paint after a mode switch the axis may still hold a linear range
            return [format_quantity(10.0 ** max(-6.0, min(12.0, float(v))), "uA", 3) for v in values]
        lo, hi = self.range if self.range else (0.0, 1.0)
        top = max(abs(lo), abs(hi))
        if top >= 2000.0:
            f, u = 1e3, "mA"
        elif top < 2.0:
            f, u = 1e-3, "nA"
        else:
            f, u = 1.0, "µA"
        step = (spacing or 1.0) / f
        dec = 0 if step >= 1 else min(4, int(math.ceil(-math.log10(step))))
        return [f"{v / f:.{dec}f} {u}" for v in values]
