"""Unit formatting and the measured/computed/estimated quality model.

Internal units (never mixed):
    current  - microamperes (uA), float32 in buffers
    time     - nanoseconds (int64) on the session timeline; seconds in results
    charge   - microcoulombs (uC) = uA * s
    energy   - microjoules (uJ)   = uC * V

Every derived number carries a :class:`Basis` so the UI and exports can tell
the user whether a value was measured, computed exactly from measurements, or
depends on an assumption.
"""
from __future__ import annotations

import enum
import math
from dataclasses import dataclass


class Basis(str, enum.Enum):
    MEASURED = "measured"      # direct statistic of acquired samples
    COMPUTED = "computed"      # exact function of measured samples (e.g. charge = sum(I)*dt)
    ESTIMATED = "estimated"    # depends on an assumption or heuristic (voltage, thresholds, classification)

    @property
    def tag(self) -> str:
        return {"measured": "M", "computed": "C", "estimated": "E"}[self.value]


@dataclass(frozen=True)
class Quantity:
    value: float
    unit: str            # canonical base unit key: "uA", "uC", "uJ", "s", "count", "%", ...
    basis: Basis
    note: str = ""

    def fmt(self, digits: int = 4) -> str:
        return format_quantity(self.value, self.unit, digits)


_CURRENT = [(1e-3, "nA"), (1.0, "µA"), (1e3, "mA"), (1e6, "A")]
_CHARGE = [(1e-3, "nC"), (1.0, "µC"), (1e3, "mC"), (1e6, "C")]
_ENERGY = [(1e-3, "nJ"), (1.0, "µJ"), (1e3, "mJ"), (1e6, "J")]
_TIME = [(1e-9, "ns"), (1e-6, "µs"), (1e-3, "ms"), (1.0, "s")]
_CHARGE_AH = [(1e-3, "nAh"), (1.0, "µAh"), (1e3, "mAh"), (1e6, "Ah")]
_FREQ = [(1.0, "Hz"), (1e3, "kHz"), (1e6, "MHz")]


def _scaled(value: float, steps: list, digits: int) -> str:
    if value is None or value != value:
        return "-"
    if math.isinf(value):
        return "inf" if value > 0 else "-inf"
    a = abs(value)
    if a == 0:
        return f"0 {steps[1][1] if len(steps) > 1 and steps[0][1] in ('nA', 'nC', 'nJ', 'ns', 'nAh', 'nWh') else steps[0][1]}"
    chosen = steps[0]
    for factor, name in steps:
        if a >= factor:
            chosen = (factor, name)
    return f"{value / chosen[0]:.{digits}g} {chosen[1]}"


def format_quantity(value: float, unit: str, digits: int = 4) -> str:
    table = {
        "uA": _CURRENT, "uC": _CHARGE, "uJ": _ENERGY, "s": _TIME,
        "uAh": _CHARGE_AH, "uWh": [(1e-3, "nWh"), (1.0, "µWh"), (1e3, "mWh"), (1e6, "Wh")], "Hz": _FREQ,
    }.get(unit)
    if table is not None:
        return _scaled(value, table, digits)
    if unit == "count":
        return "-" if value != value else f"{int(round(value)):,}"
    if unit == "%":
        return "-" if value != value else f"{value:.{digits}g} %"
    return "-" if value != value else f"{value:.{digits}g} {unit}"


def format_current_ua(v: float, digits: int = 4) -> str:
    return format_quantity(v, "uA", digits)


def format_time_s(seconds: float, precision: int = 6) -> str:
    return f"{seconds:.{precision}f}"


def uc_to_uah(uc: float) -> float:
    """microcoulombs -> microampere-hours."""
    return uc / 3600.0


def uj_to_uwh(uj: float) -> float:
    """microjoules -> microwatt-hours."""
    return uj / 3600.0
