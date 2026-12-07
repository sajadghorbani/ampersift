"""Consistency checks of a battery model: does the engine reproduce what the model's own datasheet says?

Used by the import review (before the user approves a model) and by the library builder. A check never changes the model.
"""
from __future__ import annotations

from typing import List

import numpy as np

from .ai_import import Issue
from .engine import BatteryEngine, LoadProfile
from .model import BatteryModel


def _discharge_capacity(eng: BatteryEngine, i_ma: float, temp_c: float, soc0: float = 1.0) -> float:
    """mAh delivered by the engine at a constant current to the cut-off (simulated in 1 % steps of the expected capacity)."""
    eng.reset(soc0, temp_c)
    q = eng.q_ref_mah(i_ma, temp_c)
    dt = max(1.0, q / 400.0 / (i_ma / 3600.0))
    for _ in range(2000):
        st = eng.step(dt, i_ma / 1000.0, temp_c)
        if st.depleted:
            break
    return float(st.used_mah)


def check_model(model: BatteryModel) -> List[Issue]:
    out: List[Issue] = []
    try:
        eng = BatteryEngine(model)
    except ValueError as exc:
        return [Issue("error", "model", str(exc))]
    for c in model.warnings():
        out.append(Issue("info", "model", c))
    for c in sorted(model.discharge_curves, key=lambda c: (c.temp_c, c.current_ma)):
        sim = _discharge_capacity(eng, c.current_ma, c.temp_c)
        ref = c.end_capacity()
        err = abs(sim - ref) / ref if ref else 1.0
        level = "info" if err <= 0.05 else "warning"
        out.append(Issue(level, f"{c.current_ma:g} mA / {c.temp_c:g} °C",
                         f"simulated capacity {sim:.0f} mAh against {ref:.0f} mAh read from the curve ({err * 100:.1f} % apart)"))
        # the voltage half way through the discharge must match the curve it was built from
        half = float(np.interp(0.5 * ref, c.capacity_mah, c.voltage_v))
        v_ss, _v0, _fl = eng.loaded_voltage(0.5, c.current_ma, c.temp_c)
        if abs(v_ss - half) > 0.03:
            out.append(Issue("warning", f"{c.current_ma:g} mA / {c.temp_c:g} °C",
                             f"voltage at half discharge is {v_ss:.3f} V in the engine but {half:.3f} V on the curve"))
    cap = model.get("capacity_mah")
    ref_i, ref_t = model.get("capacity_ref_ma"), model.get("capacity_ref_temp_c", 23.0)
    if cap and ref_i:
        sim = _discharge_capacity(eng, ref_i, ref_t)
        err = abs(sim - cap) / cap
        out.append(Issue("info" if err <= 0.1 else "warning", "nominal capacity",
                         f"simulated {sim:.0f} mAh at {ref_i:g} mA / {ref_t:g} °C against {cap:g} mAh on the datasheet "
                         f"({err * 100:.1f} % apart)"))
    eng.reset(1.0, ref_t)
    est = eng.estimate(LoadProfile(mean_a=(ref_i or 1.0) / 1000.0), ref_t)
    out.append(Issue("info", "runtime estimate", f"at {ref_i or 1.0:g} mA the estimate is {est.seconds / 3600:.0f} h, uncertainty ±{est.sigma * 100:.0f} % ({est.confidence})"))
    return out
