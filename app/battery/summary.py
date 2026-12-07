"""Short, honest summaries of a battery model for the UI: what kind of data it rests on, how far to trust it, its resistance."""
from __future__ import annotations

from typing import Optional, Tuple

from .engine import BatteryEngine, LoadProfile
from .model import KIND_DATASHEET, KIND_ESTIMATED, KIND_GRAPH, KIND_MANUAL, BatteryModel


def data_type(model: BatteryModel) -> str:
    """"Manufacturer + Graphs": the kinds of the numbers the model is made of (curves and printed values; software defaults are not listed)."""
    kinds = {v.kind for v in model.params.values()} | {c.kind for c in model.discharge_curves} | {c.kind for c in model.voltage_vs_temp}
    parts = []
    if KIND_DATASHEET in kinds:
        parts.append("Manufacturer")
    if KIND_GRAPH in kinds:
        parts.append("Graphs")
    if KIND_MANUAL in kinds:
        parts.append("Manual")
    if KIND_ESTIMATED in kinds:
        parts.append("Estimates")
    return " + ".join(parts) or "No data"


def confidence(model: BatteryModel) -> Tuple[str, float]:
    """("high" | "medium" | "low", relative uncertainty) of the runtime estimate at the model's reference load and temperature."""
    try:
        eng = BatteryEngine(model)
    except ValueError:
        return "low", 1.0
    ref_ma = float(model.get("capacity_ref_ma", max(float(model.get("capacity_mah", 1000)) / 1000.0, 0.01)))
    est = eng.estimate(LoadProfile(mean_a=ref_ma / 1000.0), float(model.get("capacity_ref_temp_c", 23.0)))
    return est.confidence, est.sigma


def resistance_ohm(model: BatteryModel) -> Optional[Tuple[float, str, str]]:
    """(ohm, kind, how) - the datasheet's internal resistance, else the resistance the discharge curves imply at half discharge
    between their two lowest currents; None when the model has neither."""
    r = model.params.get("r_internal_ohm")
    if r is not None:
        return r.value, r.kind, "datasheet value"
    try:
        eng = BatteryEngine(model)
    except ValueError:
        return None
    cs = eng._anchor
    if len(cs.currents_ma) < 2:
        return None
    v_lo, _ = eng._set_v(cs, [0.5], float(cs.currents_ma[0]))
    v_hi, _ = eng._set_v(cs, [0.5], float(cs.currents_ma[-1]))
    di = (cs.currents_ma[-1] - cs.currents_ma[0]) / 1000.0
    if di <= 0:
        return None
    return float(max(0.0, (v_lo[0] - v_hi[0]) / di)), KIND_GRAPH, (
        f"slope of the {cs.currents_ma[0]:g} and {cs.currents_ma[-1]:g} mA curves at half discharge")


def c_rate(model: BatteryModel, current_ma: float) -> float:
    cap = model.get("capacity_mah") or 1.0
    return current_ma / cap


def c_rate_text(model: BatteryModel, current_ma: float) -> str:
    c = c_rate(model, current_ma)
    return f"{c:.3g} C" if c >= 0.001 else f"{c:.2g} C"


def origin_text(model: BatteryModel) -> str:
    if model.builtin:
        return f"Predefined ({model.manufacturer.split()[0]})" if model.manufacturer else "Predefined"
    return "Imported from a datasheet" if model.source_file else "User defined"


def provenance_note(model: BatteryModel) -> str:
    maker = f"{model.manufacturer} {model.part_number}".strip() or model.name
    if not model.discharge_curves:
        return f"This model rests on values entered for {maker}; it has no discharge curves, so the voltage follows a generic curve."
    text = f"This model is based on the {maker} datasheet. Graph data was extracted from the manufacturer's curves"
    if model.ai_assisted:
        text += " with AI assistance, and every claim was checked against the datasheet text and geometry"
    return text + "."
