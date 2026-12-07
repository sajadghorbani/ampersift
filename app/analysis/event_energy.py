"""Energy per event: what each occurrence of something - a UART line like ``TX done``, a marker, a logic edge - costs in charge and energy.

For every event a window of the current is cut out - from ``pre_s`` before it to ``post_s`` after it, or up to the next event of the same kind - and
its exact statistics are read (``PowerStream.stats``): duration, mean and peak current, charge, and energy when the supply voltage is known. A
*baseline* current - what the device draws anyway, its sleep floor - may be subtracted, so that ``net_charge`` is what the event itself costs. The
figures of all the events are summarised (count, mean, spread, extremes, total), so "one transmission costs 41 uJ +- 3" is one call. Pure: the
scripting module (``scripting/power.py``) finds the events and the stream.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..storage.power_stream import PowerStream
from .power_states import analyze


@dataclass
class EventCost:
    """One event and the current around it. Currents in uA, charge in uC, energy in uJ (None without a supply voltage), times in ns / s."""
    t_ns: int
    label: str
    source_id: str
    t0_ns: int
    t1_ns: int
    duration_s: float
    mean_ua: float
    max_ua: float
    charge_uc: float
    energy_uj: Optional[float]
    net_charge_uc: float                       # the charge above the baseline current over the same window
    net_energy_uj: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        """In SI units (s, A, C, J) with plain numbers."""
        return {"t": self.t_ns / 1e9, "label": self.label, "source": self.source_id, "start": self.t0_ns / 1e9, "end": self.t1_ns / 1e9,
                "duration": self.duration_s, "mean": self.mean_ua * 1e-6, "peak": self.max_ua * 1e-6, "charge": self.charge_uc * 1e-6,
                "energy": None if self.energy_uj is None else self.energy_uj * 1e-6, "net_charge": self.net_charge_uc * 1e-6,
                "net_energy": None if self.net_energy_uj is None else self.net_energy_uj * 1e-6}


def baseline_ua(stream: PowerStream, t0_ns: float, t1_ns: float, voltage_mv: Optional[float] = None) -> Optional[float]:
    """What the device draws between its events: the mean current of the lowest power state of the window (``power_states.analyze``); None when the
    window shows one level only (there is no floor to take away)."""
    res = analyze(stream, t0_ns, t1_ns, voltage_mv=voltage_mv)
    if res is None or len(res.states) < 2:
        return None
    return float(res.states[0].mean_ua)


def event_costs(stream: PowerStream, events: Sequence[Tuple[int, str, str]], *, pre_s: float = 0.0, post_s: float = 0.05, until_next: bool = False,
                limit_ns: Optional[int] = None, voltage_mv: Optional[float] = None, baseline: Optional[float] = None) -> List[EventCost]:
    """The cost of each event ``(t_ns, label, source_id)`` (time order is not needed): its window is ``pre_s`` before to ``post_s`` after it, or - with
    ``until_next`` - from ``pre_s`` before it to ``pre_s`` before the next event (the last one to ``limit_ns``, default its ``post_s``). ``baseline`` (uA) is
    taken away from the current for the ``net_*`` figures (None: nothing is taken away). An event whose window holds no samples is left out."""
    ordered = sorted(events, key=lambda e: e[0])
    pre, post = int(pre_s * 1e9), int(post_s * 1e9)
    out: List[EventCost] = []
    for i, (t, label, src) in enumerate(ordered):
        a = t - pre
        if until_next:
            b = (ordered[i + 1][0] - pre) if i + 1 < len(ordered) else (limit_ns if limit_ns is not None else t + post)
        else:
            b = t + post
        if b <= a:
            continue
        ws = stream.stats(a, b, voltage_mv)
        if ws is None or ws.n_valid == 0 or not math.isfinite(ws.mean_ua):
            continue
        floor = 0.0 if baseline is None else float(baseline)
        net_q = ws.charge_uc - floor * ws.n_valid / ws.rate_hz
        volt = ws.voltage_mv
        out.append(EventCost(int(t), label, src, int(a), int(b), ws.duration_s, float(ws.mean_ua), float(ws.max_ua), float(ws.charge_uc),
                             None if volt is None else float(ws.charge_uc * volt / 1000.0), float(net_q), None if volt is None else float(net_q * volt / 1000.0)))
    return out


def _spread(values: List[float]) -> Dict[str, Optional[float]]:
    if not values:
        return {"mean": None, "std": None, "min": None, "max": None}
    m = sum(values) / len(values)
    return {"mean": m, "std": math.sqrt(sum((v - m) ** 2 for v in values) / len(values)), "min": min(values), "max": max(values)}


def summarize(costs: Sequence[EventCost]) -> Dict[str, Any]:
    """The events together, in SI units: ``n``, the total and the spread (``mean``, ``std``, ``min``, ``max``) of the charge, the net charge, the energy
    (when known), the net energy and the duration."""
    out: Dict[str, Any] = {"n": len(costs)}
    for key, vals, scale in (("charge", [c.charge_uc for c in costs], 1e-6), ("net_charge", [c.net_charge_uc for c in costs], 1e-6),
                             ("duration", [c.duration_s for c in costs], 1.0)):
        out[key] = {**{k: None if v is None else v * scale for k, v in _spread(vals).items()}, "total": sum(vals) * scale}
    for key, vals in (("energy", [c.energy_uj for c in costs if c.energy_uj is not None]), ("net_energy", [c.net_energy_uj for c in costs if c.net_energy_uj is not None])):
        out[key] = {**{k: None if v is None else v * 1e-6 for k, v in _spread(vals).items()}, "total": sum(vals) * 1e-6} if vals else None
    return out
