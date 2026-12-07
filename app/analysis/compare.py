"""Compare selected time windows, possibly from different recordings."""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

import numpy as np

from ..core.units import Basis
from ..storage.power_stream import PowerStream, WindowStats


@dataclass
class WindowSpec:
    label: str
    stream: PowerStream
    t0_ns: float
    t1_ns: float
    voltage_mv: Optional[float] = None
    voltage_basis: Optional[str] = None


@dataclass
class Curve:
    t_rel_s: np.ndarray
    mn: np.ndarray
    mx: np.ndarray
    mean: np.ndarray


@dataclass
class DiffRow:
    name: str
    unit: str
    a: Optional[float]
    b: Optional[float]
    delta: Optional[float]
    delta_pct: Optional[float]
    basis: Basis
    note: str = ""


@dataclass
class Comparison:
    a: WindowStats
    b: WindowStats
    rows: List[DiffRow]
    curve_a: Curve
    curve_b: Curve
    duration_mismatch: bool


def _curve(spec: WindowSpec, max_points: int) -> Curve:
    envs = spec.stream.query_envelope(spec.t0_ns, spec.t1_ns, max_points)
    if not envs:
        z = np.empty(0)
        return Curve(z, z, z, z)
    t = np.concatenate([e.t_ns for e in envs])
    return Curve((t - spec.t0_ns) / 1e9, np.concatenate([e.mn for e in envs]),
                 np.concatenate([e.mx for e in envs]), np.concatenate([e.mean for e in envs]))


def compare_windows(a: WindowSpec, b: WindowSpec, max_points: int = 1500) -> Optional[Comparison]:
    sa = a.stream.stats(a.t0_ns, a.t1_ns, a.voltage_mv, a.voltage_basis)
    sb = b.stream.stats(b.t0_ns, b.t1_ns, b.voltage_mv, b.voltage_basis)
    if sa is None or sb is None or sa.n_valid == 0 or sb.n_valid == 0:
        return None
    qa, qb = dict(sa.quantities()), dict(sb.quantities())
    rows: List[DiffRow] = []
    for name in ("Duration", "Samples", "Lost samples", "Min", "Max", "Mean", "Std dev", "Charge", "Energy"):
        if name not in qa or name not in qb:
            continue
        va, vb = qa[name].value, qb[name].value
        d = vb - va
        pct = (d / va * 100.0) if va not in (0, None) and va == va else None
        rows.append(DiffRow(name, qa[name].unit, va, vb, d, pct, qa[name].basis, qa[name].note))
    mismatch = abs(sa.duration_s - sb.duration_s) > 0.02 * max(sa.duration_s, sb.duration_s)
    return Comparison(sa, sb, rows, _curve(a, max_points), _curve(b, max_points), mismatch)
