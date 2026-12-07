"""The battery simulation engine: state of charge, terminal voltage and remaining runtime of a ``BatteryModel``.

How the numbers are made (all from the model's own curves, so a better model gives a better simulation):

* **State.** ``x`` is the fraction of the capacity *at the present rate and temperature* that has been drawn (0 = fresh,
  1 = at the cut-off voltage). Drawing ``dq`` mAh at a current whose rate-dependent capacity is ``Q`` advances it by
  ``dq / Q``, so a cell that delivers 1200 mAh at 1 mA and 720 mAh at 300 mA is spent faster at 300 mA, and a change of load
  in the middle of a discharge keeps the fraction already drawn. ``Q`` follows the current averaged over ``rate_window_s``, not
  the instantaneous current: a pulsed load costs what its average costs.
* **Voltage at constant current.** The discharge curves are normalised to ``x`` and interpolated between the known currents
  (linear in log current); below the lowest and above the highest current the drop is extended with the resistance the two
  nearest curves imply (flagged as extrapolation).
* **Temperature.** With curves at several temperatures they are interpolated. With one set of curves the datasheet's stable-phase
  voltage against temperature shifts the whole curve; the capacity at a temperature then comes from where the shifted curve meets
  the cut-off voltage. Without temperature data a generic estimate of capacity against temperature is used (flagged).
* **Load response.** ``V = Voc - d_instant - d_slow``. The drop that a constant current would settle at is the gap between the
  open-circuit curve and the loaded curve; ``r_inst_fraction`` of it appears at once and the rest builds up with the time
  constant ``tau_relax_s``. At a steady current the voltage therefore equals the datasheet curve.
* **Runtime.** ``estimate`` runs the remaining discharge forward for the observed load (constant current, or constant power for
  a load that draws less current at a higher voltage) down to the cut-off voltage and states an uncertainty derived from the
  kinds of the numbers involved (datasheet / graph / estimated), from extrapolation and from how much the load varies.

Qt-free; numpy only.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

from .model import KIND_ESTIMATED, KIND_GRAPH, BatteryModel, DischargeCurve

NX = 501                                       # points of the normalised curve grid
XS = np.linspace(0.0, 1.0, NX)
MIN_I_MA = 1e-6                                # currents below this are treated as this when taking logarithms
FOREVER_S = 100 * 365.25 * 86400.0             # "no limit": a load too small for the estimate to be meaningful
#: capacity against temperature when the model has no data at all (generic primary lithium; always flagged ``estimated``)
GENERIC_CAP_VS_T = ((-40.0, 0.55), (-20.0, 0.80), (0.0, 0.93), (23.0, 1.0), (45.0, 1.0), (70.0, 0.97))


def _log_ma(i_ma: float) -> float:
    return math.log10(max(float(i_ma), MIN_I_MA))


@dataclass
class _CurveSet:
    """The curves of one temperature, normalised to the depth of discharge ``x``."""
    temp_c: float
    currents_ma: np.ndarray                    # ascending
    q_end_mah: np.ndarray                      # capacity to the end of each curve
    v: np.ndarray                              # (n currents, NX) voltage at XS
    logi: np.ndarray = field(default=None)

    def __post_init__(self) -> None:
        self.logi = np.log10(np.maximum(self.currents_ma, MIN_I_MA))


def _normalise(c: DischargeCurve) -> Tuple[float, np.ndarray]:
    cap = np.asarray(c.capacity_mah, dtype=float)
    v = np.asarray(c.voltage_v, dtype=float)
    order = np.argsort(cap, kind="stable")
    cap, v = cap[order], v[order]
    q_end = float(cap[-1])
    if q_end <= 0:
        raise ValueError("a discharge curve needs a positive end capacity")
    return q_end, np.interp(XS * q_end, cap, v)


@dataclass
class BatteryState:
    soc: float                                 # 0..1, chemical state of charge (1 - x)
    x: float                                   # depth of discharge at the present rate / temperature
    v_term: float                              # simulated terminal voltage (V)
    v_open: float                              # open-circuit voltage (V)
    used_mah: float
    remaining_mah: float                       # usable to the cut-off at the present rate and temperature
    i_eff_a: float                             # the averaged current that decides the capacity
    temp_c: float
    depleted: bool
    flags: Tuple[str, ...] = ()                # extrapolation / limit notes valid for this state

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("soc", "x", "v_term", "v_open", "used_mah", "remaining_mah", "i_eff_a", "temp_c",
                                              "depleted")} | {"flags": list(self.flags)}


@dataclass
class LoadProfile:
    """What the load has been doing, as the runtime estimate needs it."""
    mean_a: float
    peak_a: float = 0.0
    mean_w: float = 0.0
    mode: str = "current"                      # "current": the load draws the same current whatever the voltage; "power": same power
    cv: float = 0.0                            # variation of the load between 30 s blocks of the observation window (std / mean)
    span_s: float = 1e12                       # how long the load has been observed (unknown = long enough)


@dataclass
class RuntimeEstimate:
    seconds: float
    low_s: float
    high_s: float
    sigma: float                               # relative, one sigma
    confidence: str                            # "high" | "medium" | "low"
    reasons: Tuple[str, ...]
    basis: str
    mean_ma: float
    peak_ma: float


class BatteryEngine:
    def __init__(self, model: BatteryModel, soc0: float = 1.0, temp_c: float = 23.0, dut_min_v: float = 0.0) -> None:
        problems = model.problems()
        if problems:
            raise ValueError("The battery model is not usable: " + " ".join(problems))
        self.model = model
        self.k0 = float(model.get("r_inst_fraction", 0.4))
        self.tau_s = max(0.01, float(model.get("tau_relax_s", 8.0)))
        self.rate_window_s = max(1.0, float(model.get("rate_window_s", 60.0)))
        self.cutoff_v = float(model.get("cutoff_v"))
        self.dut_min_v = max(0.0, float(dut_min_v))
        self.cap_mah = float(model.get("capacity_mah"))
        self._notes: List[str] = []
        self._build()
        self.reset(soc0, temp_c)

    # ------------------------------------------------------------------ model -> tables
    def _build(self) -> None:
        m = self.model
        curves = list(m.discharge_curves)
        if not curves:
            curves = [self._synthetic_curve()]
            self._notes.append("no discharge curves: a generic curve is used")
        by_t: Dict[float, Dict[float, DischargeCurve]] = {}
        for c in curves:
            by_t.setdefault(round(c.temp_c, 3), {})[round(c.current_ma, 9)] = c
        self.sets: List[_CurveSet] = []
        for t in sorted(by_t):
            items = [by_t[t][i] for i in sorted(by_t[t])]
            qs, vs = zip(*[_normalise(c) for c in items])
            self.sets.append(_CurveSet(t, np.array([c.current_ma for c in items], dtype=float), np.array(qs), np.vstack(vs)))
        self.ref_temp_c = self.sets[0].temp_c if len(self.sets) == 1 else None
        # the set a single-temperature model is anchored to (the one closest to the reference temperature)
        ref_t = float(m.get("capacity_ref_temp_c", 23.0))
        self._anchor = min(self.sets, key=lambda s: abs(s.temp_c - ref_t))
        self.i_lo_ma = min(s.currents_ma[0] for s in self.sets)
        self.i_hi_ma = max(s.currents_ma[-1] for s in self.sets)
        self.t_cov = m.temp_range_c() if m.discharge_curves else (ref_t, ref_t)
        # stable-phase voltage shift against temperature, relative to the anchor temperature
        self._dv: List[Tuple[float, np.ndarray, np.ndarray]] = []
        for tc in sorted(m.voltage_vs_temp, key=lambda c: c.current_ma):
            order = np.argsort(tc.temp_c)
            t = np.asarray(tc.temp_c, float)[order]
            v = np.asarray(tc.voltage_v, float)[order]
            self._dv.append((_log_ma(tc.current_ma), t, v - float(np.interp(self._anchor.temp_c, t, v))))
        self._cap_vs_t = sorted(((c.temp_c, c.factor) for c in m.capacity_vs_temp))
        self._use_generic_cap = not (self._cap_vs_t or self._dv or len(self.sets) > 1)
        self._r_single = self._single_curve_resistance()

    def _synthetic_curve(self) -> DischargeCurve:
        m = self.model
        vnom, cut = float(m.get("v_nominal")), float(m.get("cutoff_v"))
        cap = float(m.get("capacity_mah"))
        ref_ma = float(m.get("capacity_ref_ma", max(cap / 1000.0, 0.01)))
        xs = np.linspace(0, 1, 41)
        v = vnom - (vnom - cut) * xs ** 9                       # flat, then a knee at the end
        return DischargeCurve(ref_ma, float(m.get("capacity_ref_temp_c", 23.0)), list(xs * cap), list(v), KIND_ESTIMATED,
                              "generic curve built from the nominal values")

    def _single_curve_resistance(self) -> float:
        """Resistance (Ω) used to extend a curve family beyond its currents."""
        r = self.model.get("r_internal_ohm")
        if r:
            return float(r)
        imax = self.model.get("max_continuous_ma")
        vnom = float(self.model.get("v_nominal"))
        return 0.15 * vnom / (imax / 1000.0) if imax else 1.0

    # ------------------------------------------------------------------ lookups
    def _set_v(self, cs: _CurveSet, xs, i_ma: float):
        """Voltage of one temperature set at depth(s) ``xs`` and current ``i_ma``; returns (v, extrapolated)."""
        xs = np.asarray(xs, dtype=float)
        rows = [np.interp(xs, XS, cs.v[k]) for k in range(len(cs.currents_ma))]
        li = _log_ma(i_ma)
        n = len(rows)
        if n == 1:
            r_ohm = self._r_single
            return rows[0] - (i_ma - cs.currents_ma[0]) * 1e-3 * r_ohm, abs(li - cs.logi[0]) > 0.35
        if li <= cs.logi[0]:
            # below the lowest current: less drop than the lowest curve, by the resistance of the two lowest curves
            r_ohm = max(0.0, float(np.mean(rows[0] - rows[1]) / ((cs.currents_ma[1] - cs.currents_ma[0]) * 1e-3)))
            out = rows[0] + (cs.currents_ma[0] - i_ma) * 1e-3 * r_ohm
            return out, False
        if li >= cs.logi[-1]:
            r_ohm = max(0.0, float(np.mean(rows[-2] - rows[-1]) / ((cs.currents_ma[-1] - cs.currents_ma[-2]) * 1e-3)))
            out = rows[-1] - (i_ma - cs.currents_ma[-1]) * 1e-3 * r_ohm
            return out, i_ma > cs.currents_ma[-1] * 1.02
        k = int(np.searchsorted(cs.logi, li, side="right")) - 1
        f = (li - cs.logi[k]) / (cs.logi[k + 1] - cs.logi[k])
        return rows[k] * (1 - f) + rows[k + 1] * f, False

    def _set_q(self, cs: _CurveSet, i_ma: float) -> float:
        li = _log_ma(i_ma)
        n = len(cs.currents_ma)
        if n == 1 or li <= cs.logi[0]:
            return float(cs.q_end_mah[0])
        if li >= cs.logi[-1]:
            slope = (cs.q_end_mah[-1] - cs.q_end_mah[-2]) / (cs.logi[-1] - cs.logi[-2])
            return float(max(cs.q_end_mah[-1] + slope * (li - cs.logi[-1]), 0.3 * cs.q_end_mah[-1]))
        return float(np.interp(li, cs.logi, cs.q_end_mah))

    def _dv_temp(self, i_ma: float, temp_c: float) -> Tuple[float, bool]:
        """Voltage shift (V) of the stable phase at ``temp_c`` relative to the anchor temperature, and whether it is outside the data."""
        if not self._dv:
            return 0.0, False
        li = _log_ma(i_ma)
        vals, outside = [], False
        for lj, t, dv in self._dv:
            vals.append(float(np.interp(temp_c, t, dv)))
            outside = outside or temp_c < t[0] - 0.5 or temp_c > t[-1] + 0.5
        lis = [lj for lj, _t, _dv in self._dv]
        return float(np.interp(li, lis, vals)), outside

    def _cap_factor(self, temp_c: float) -> float:
        """Capacity factor from a table of the model (or the generic estimate), relative to its anchor temperature."""
        if self._cap_vs_t:
            t, f = zip(*self._cap_vs_t)
            anchor = float(np.interp(self._anchor.temp_c, t, f)) or 1.0
            return float(np.interp(temp_c, t, f)) / anchor
        if self._use_generic_cap:
            t, f = zip(*GENERIC_CAP_VS_T)
            anchor = float(np.interp(self._anchor.temp_c, t, f)) or 1.0
            return float(np.interp(temp_c, t, f)) / anchor
        return 1.0

    def _v_vec(self, xs, i_ma: float, temp_c: float):
        """Constant-current terminal voltage at depths ``xs`` (array) and the flags that apply."""
        flags: List[str] = []
        if len(self.sets) > 1:
            ts = [s.temp_c for s in self.sets]
            if temp_c <= ts[0]:
                v, ex = self._set_v(self.sets[0], xs, i_ma)
                if temp_c < ts[0] - 0.5:
                    flags.append("temperature below the measured curves")
            elif temp_c >= ts[-1]:
                v, ex = self._set_v(self.sets[-1], xs, i_ma)
                if temp_c > ts[-1] + 0.5:
                    flags.append("temperature above the measured curves")
            else:
                k = int(np.searchsorted(ts, temp_c, side="right")) - 1
                f = (temp_c - ts[k]) / (ts[k + 1] - ts[k])
                va, ex = self._set_v(self.sets[k], xs, i_ma)
                vb, _ = self._set_v(self.sets[k + 1], xs, i_ma)
                v = va * (1 - f) + vb * f
        else:
            v, ex = self._set_v(self._anchor, xs, i_ma)
            dv, outside = self._dv_temp(i_ma, temp_c)
            v = v + dv
            if outside:
                flags.append("temperature outside the voltage-against-temperature data")
        if ex:
            flags.append("current outside the measured curves")
        return v, flags

    def q_ref_mah(self, i_ma: float, temp_c: float) -> float:
        """Capacity (mAh) at constant current ``i_ma`` and ``temp_c`` before the temperature-dependent cut-off effect."""
        if len(self.sets) > 1:
            ts = [s.temp_c for s in self.sets]
            if temp_c <= ts[0]:
                return self._set_q(self.sets[0], i_ma)
            if temp_c >= ts[-1]:
                return self._set_q(self.sets[-1], i_ma)
            k = int(np.searchsorted(ts, temp_c, side="right")) - 1
            f = (temp_c - ts[k]) / (ts[k + 1] - ts[k])
            return self._set_q(self.sets[k], i_ma) * (1 - f) + self._set_q(self.sets[k + 1], i_ma) * f
        return self._set_q(self._anchor, i_ma) * self._cap_factor(temp_c)

    def cutoff_x(self, i_ma: float, temp_c: float, cutoff_v: Optional[float] = None) -> float:
        """Depth of discharge at which the constant-current voltage reaches the cut-off (1 when the curve ends first)."""
        cut = self.cutoff_v if cutoff_v is None else cutoff_v
        v, _ = self._v_vec(XS, i_ma, temp_c)
        above = np.nonzero(v > cut)[0]
        if len(above) == 0:
            return 0.0
        k = int(above[-1])
        if k >= NX - 1:
            return 1.0
        v0, v1 = float(v[k]), float(v[k + 1])
        return float(XS[k] + (XS[k + 1] - XS[k]) * (v0 - cut) / (v0 - v1)) if v0 != v1 else float(XS[k])

    def open_voltage(self, x: float, temp_c: float) -> float:
        v, _ = self._v_vec(np.array([x]), max(self.i_lo_ma * 0.01, 1e-4), temp_c)
        return float(v[0])

    def loaded_voltage(self, x: float, i_ma: float, temp_c: float) -> Tuple[float, float, List[str]]:
        """(steady terminal voltage, open-circuit voltage, flags) at depth ``x`` and constant current."""
        v, flags = self._v_vec(np.array([x]), i_ma, temp_c)
        v0 = self.open_voltage(x, temp_c)
        return float(min(v[0], v0)), v0, flags

    # ------------------------------------------------------------------ dynamics
    def reset(self, soc0: float = 1.0, temp_c: float = 23.0) -> None:
        self.x = min(1.0, max(0.0, 1.0 - float(soc0)))
        self.temp_c = float(temp_c)
        self.i_eff_a = 0.0
        self._ieff_init = False
        self.d1 = 0.0                                     # the slowly building part of the drop (V)
        self.used_mah = 0.0
        self.elapsed_s = 0.0
        self._state: Optional[BatteryState] = None
        self.step(0.0, 0.0, temp_c)
        self._ieff_init = False                           # the first real load sets the averaged current, not a blend from zero

    def step(self, dt_s: float, i_a: float, temp_c: float, i_peak_a: Optional[float] = None) -> BatteryState:
        """Advance by ``dt_s`` seconds of a mean current ``i_a`` (A, drawn from the cell) at ``temp_c``."""
        dt = max(0.0, float(dt_s))
        i_a = max(0.0, float(i_a))
        self.temp_c = float(temp_c)
        if not self._ieff_init:
            self.i_eff_a, self._ieff_init = i_a, True
        elif dt > 0:
            self.i_eff_a += (i_a - self.i_eff_a) * (1.0 - math.exp(-dt / self.rate_window_s))
        i_ma = i_a * 1e3
        if dt > 0:
            q = max(self.q_ref_mah(max(self.i_eff_a * 1e3, 1e-3), temp_c), 1e-9)
            dq = i_ma * dt / 3600.0
            self.used_mah += dq
            self.x = min(1.0, self.x + dq / q)
            self.elapsed_s += dt
        v_ss, v0, flags = self.loaded_voltage(self.x, max(i_ma, 1e-3), temp_c)
        drop = max(0.0, v0 - v_ss) if i_ma > 1e-3 else 0.0
        target = (1.0 - self.k0) * drop
        if dt > 0:
            self.d1 += (target - self.d1) * (1.0 - math.exp(-dt / self.tau_s))
        else:
            self.d1 = min(self.d1, target) if self._state is not None else target if i_ma > 1e-3 else 0.0
        v = v0 - self.k0 * drop - self.d1
        cut = max(self.cutoff_v, self.dut_min_v)
        depleted = self.x >= 1.0 or v <= cut
        if i_peak_a is not None and i_peak_a > i_a:
            depleted = depleted or self.voltage_under(i_peak_a) <= cut
        x_c = self.cutoff_x(max(self.i_eff_a * 1e3, 1e-3), temp_c, cut)
        q_now = self.q_ref_mah(max(self.i_eff_a * 1e3, 1e-3), temp_c)
        remaining = 0.0 if depleted else max(0.0, (x_c - self.x) * q_now)
        self._state = BatteryState(soc=1.0 - self.x, x=self.x, v_term=float(v), v_open=float(v0), used_mah=self.used_mah,
                                   remaining_mah=remaining, i_eff_a=self.i_eff_a, temp_c=self.temp_c, depleted=bool(depleted),
                                   flags=tuple(dict.fromkeys(flags)))
        return self._state

    @property
    def state(self) -> BatteryState:
        return self._state

    def voltage_under(self, i_a: float) -> float:
        """Terminal voltage the cell would show at once under a (peak) current, with the slow drop as it is now."""
        i_ma = max(i_a * 1e3, 1e-3)
        v_ss, v0, _ = self.loaded_voltage(self.x, i_ma, self.temp_c)
        return float(v0 - self.k0 * max(0.0, v0 - v_ss) - self.d1)

    # ------------------------------------------------------------------ runtime estimate
    def estimate(self, load: LoadProfile, temp_c: Optional[float] = None, x_from: Optional[float] = None) -> RuntimeEstimate:
        t = self.temp_c if temp_c is None else float(temp_c)
        x0 = self.x if x_from is None else float(x_from)
        i_ma = max(load.mean_a * 1e3, 0.0)
        peak_ma = max(load.peak_a * 1e3, i_ma)
        cut = max(self.cutoff_v, self.dut_min_v)
        reasons: List[str] = []
        basis = "constant current"
        if i_ma < 1e-3:
            return RuntimeEstimate(FOREVER_S, FOREVER_S, FOREVER_S, 0.0, "low", ("the load current is too small to estimate",),
                                   basis, i_ma, peak_ma)
        seconds = self._seconds(x0, i_ma, peak_ma, t, cut, load.mode, load.mean_w, 1.0)
        sigma, reasons = self._sigma(i_ma, peak_ma, t, load)
        low = self._seconds(x0, i_ma, peak_ma, t, cut, load.mode, load.mean_w, max(0.05, 1.0 - sigma))
        high = self._seconds(x0, i_ma, peak_ma, t, cut, load.mode, load.mean_w, 1.0 + sigma)
        if load.mode == "power" and load.mean_w > 0:
            basis = "constant power"
        conf = "high" if sigma <= 0.06 else "medium" if sigma <= 0.15 else "low"
        return RuntimeEstimate(float(seconds), float(low), float(high), float(sigma), conf, tuple(reasons), basis, i_ma, peak_ma)

    def _seconds(self, x0: float, i_ma: float, peak_ma: float, temp_c: float, cut: float, mode: str, p_w: float, cap_scale: float) -> float:
        if x0 >= 1.0:
            return 0.0
        if mode == "power" and p_w > 0:
            return self._seconds_power(x0, p_w, peak_ma, temp_c, cut, cap_scale)
        x_end = min(self.cutoff_x(i_ma, temp_c, cut), self._peak_cutoff_x(i_ma, peak_ma, temp_c, cut))
        span = x_end - x0
        if span <= 0:
            return 0.0
        q = self.q_ref_mah(i_ma, temp_c) * cap_scale
        return float(span * q / i_ma * 3600.0)

    def _peak_cutoff_x(self, i_ma: float, peak_ma: float, temp_c: float, cut: float) -> float:
        """Depth at which the brown-out under the peak current reaches the cut-off (1 when peaks are no worse than the mean)."""
        if peak_ma <= i_ma * 1.05:
            return 1.0
        v_open, _ = self._v_vec(XS, max(self.i_lo_ma * 0.01, 1e-4), temp_c)
        v_mean, _ = self._v_vec(XS, i_ma, temp_c)
        v_peak, _ = self._v_vec(XS, peak_ma, temp_c)
        v_open = np.maximum(v_open, np.maximum(v_mean, v_peak))
        under = v_open - self.k0 * np.maximum(0.0, v_open - v_peak) - (1.0 - self.k0) * np.maximum(0.0, v_open - v_mean)
        above = np.nonzero(under > cut)[0]
        if len(above) == 0:
            return 0.0
        return float(XS[int(above[-1])])

    def _seconds_power(self, x0: float, p_w: float, peak_ma: float, temp_c: float, cut: float, cap_scale: float, n: int = 120) -> float:
        xs = np.linspace(x0, 1.0, n + 1)
        i_ma = np.full(n + 1, max(p_w / max(self._v_guess(x0, temp_c), 0.1) * 1e3, 1e-3))
        for _ in range(3):                                         # the current that gives the power at the voltage it produces
            v = np.array([self.loaded_voltage(float(x), float(i), temp_c)[0] for x, i in zip(xs, i_ma)])
            i_ma = np.maximum(p_w / np.maximum(v, 0.1) * 1e3, 1e-3)
        v = np.array([self.loaded_voltage(float(x), float(i), temp_c)[0] for x, i in zip(xs, i_ma)])
        ok = np.nonzero(v > cut)[0]
        if len(ok) == 0:
            return 0.0
        k = int(ok[-1])
        if k < 1:
            return 0.0
        total = 0.0
        for j in range(k):
            im = 0.5 * (i_ma[j] + i_ma[j + 1])
            q = self.q_ref_mah(im, temp_c) * cap_scale
            total += (xs[j + 1] - xs[j]) * q / im * 3600.0
        return float(total)

    def _v_guess(self, x: float, temp_c: float) -> float:
        return self.open_voltage(x, temp_c)

    def _sigma(self, i_ma: float, peak_ma: float, temp_c: float, load: LoadProfile) -> Tuple[float, List[str]]:
        base = self.model.uncertainty_sources()
        parts = {"capacity": base["capacity"], "curves": base["curves"]}
        reasons: List[str] = []
        kinds = {c.kind for c in self.model.discharge_curves}
        if not self.model.discharge_curves:
            reasons.append("no discharge curves in the model")
        elif KIND_ESTIMATED in kinds:
            reasons.append("some discharge curves are estimated")
        elif KIND_GRAPH in kinds:
            reasons.append("discharge curves are read from graphs")
        if i_ma > self.i_hi_ma * 1.02:
            parts["current_extrapolation"] = 0.05 + 0.10 * math.log10(i_ma / self.i_hi_ma)
            reasons.append(f"load {i_ma:g} mA is above the highest measured curve ({self.i_hi_ma:g} mA)")
        elif i_ma < self.i_lo_ma * 0.1:
            parts["current_extrapolation"] = 0.02
            reasons.append(f"load {i_ma * 1e3:.0f} µA is far below the lowest measured curve ({self.i_lo_ma:g} mA)")
        lo, hi = self.t_cov
        if temp_c < lo - 0.5 or temp_c > hi + 0.5:
            parts["temperature_extrapolation"] = 0.10 + 0.005 * (lo - temp_c if temp_c < lo else temp_c - hi)
            reasons.append(f"{temp_c:.0f} °C is outside the temperature range of the data ({lo:g} to {hi:g} °C)")
        elif not self.model.capacity_vs_temp and abs(temp_c - self._anchor.temp_c) > 12:
            parts["temperature_derived"] = 0.08
            reasons.append("capacity at this temperature is derived, not taken from the datasheet")
        parts["load"] = min(0.30, 0.05 + 0.5 * max(0.0, load.cv))
        if load.cv > 0.3:
            reasons.append("the load varies a lot, so the future load is uncertain")
        if load.span_s < 300.0:
            parts["observation"] = 0.20 if load.span_s < 30.0 else 0.10
            reasons.append(f"the load has been observed for only {load.span_s:.0f} s")
        if peak_ma > i_ma * 1.5 and peak_ma > self.i_hi_ma * 1.02:
            parts["peak"] = 0.05
            reasons.append("peak current is above the measured curves")
        sigma = math.sqrt(sum(v * v for v in parts.values()))
        return sigma, reasons


def kind_summary(model: BatteryModel) -> str:
    n = model.kind_counts()
    return ", ".join(f"{v} {k}" for k, v in n.items() if v)
