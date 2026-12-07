"""Power states: where a device's current goes.

A device that sleeps, listens, computes and transmits draws a handful of distinct currents. ``analyze`` finds them in a window of a PPK2 / Arc
stream - the modes of the histogram of the current on a logarithmic axis, split at the valleys between them - cuts the window into periods of one
state each (short blips are absorbed by their neighbours, as in the sleep / active analysis) and reports, per state, how long the device stays
in it, how often, and how much of the charge and energy it costs. ``battery_life`` turns a current into a life, ``what_if`` asks what would
change if a state were shorter or cheaper, and ``compare`` lines two analyses up state by state - two firmware versions, two settings, two devices.

The states are an estimate (which samples belong to which state is decided by the thresholds), but the figures of each period are the exact
statistics of its samples, like those of ``segments.segment_activity``, whose two-state classification this generalises. Pure NumPy.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np

from ..storage.power_stream import PowerStream
from .segments import _enforce_min_duration, _refine_boundary, window_series

MAX_STATES = 12
BINS_PER_DECADE = 50                        # at least this fine; a smaller ``min_ratio`` asks for finer bins (8 per ``min_ratio``) up to ``MAX_BINS_PER_DECADE``
MAX_BINS_PER_DECADE = 1000
MIN_VALLEY_DEPTH = 0.5                      # a mode counts when the valley to its higher neighbour is at most this fraction of its own height
MIN_OBSERVATIONS = 12                       # a mode needs at least this many readings (samples, or blocks of a long window): a lone block on an edge is no state
EXACT_LIMIT = 3000                          # more periods than this per run: their figures come from the series, not from the raw samples
YEAR_S = 365.25 * 86400.0


# ===================================================================================================== finding the levels
def find_thresholds(values: np.ndarray, weights: Optional[np.ndarray] = None, *, max_states: int = 6, min_ratio: float = 1.25,
                    min_share: float = 2e-4) -> List[float]:
    """The currents (in the unit of ``values``, ascending) that separate the states of a signal: the valleys between the modes of the histogram of
    ``values`` on a log axis. A mode counts when its centre is at least ``min_ratio`` times the current of its neighbour, it holds at least
    ``min_share`` of the (weighted) samples and the valley to its higher neighbour is clearly lower than the mode itself; at most ``max_states``
    modes are kept (the heaviest). A single level gives an empty list."""
    v = np.asarray(values, dtype=np.float64)
    w = np.ones_like(v) if weights is None else np.asarray(weights, dtype=np.float64)
    ok = np.isfinite(v) & (v > 0) & np.isfinite(w) & (w > 0)
    v, w = v[ok], w[ok]
    if len(v) < 16 or max_states < 2:
        return []
    lv = np.log10(v)
    lo, hi = float(lv.min()), float(lv.max())
    min_sep = math.log10(max(min_ratio, 1.0001))
    if hi - lo < min_sep:
        return []
    per_decade = min(MAX_BINS_PER_DECADE, max(BINS_PER_DECADE, int(math.ceil(8.0 / min_sep))))      # (two modes ``min_ratio`` apart are 8 bins apart)
    nbins = max(24, int(math.ceil((hi - lo) * per_decade)) + 1)
    hist, edges = np.histogram(lv, bins=nbins, range=(lo, hi), weights=w)
    seen = np.histogram(lv, bins=nbins, range=(lo, hi))[0].astype(np.float64)
    centres = 0.5 * (edges[:-1] + edges[1:])
    sigma = max(1.0, 0.25 * min_sep * per_decade)                   # (smoothed by a quarter of ``min_ratio``: such modes stay apart, ripples go)
    radius = int(math.ceil(4 * sigma))
    kernel = np.exp(-0.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    kernel /= kernel.sum()
    sm = np.convolve(np.pad(hist, radius), kernel, mode="same")[radius:-radius]
    total = float(hist.sum())
    pad = np.concatenate(([0.0], sm, [0.0]))
    peaks = [int(i) for i in np.flatnonzero((pad[1:-1] > pad[:-2]) & (pad[1:-1] >= pad[2:]))]
    if len(peaks) < 2:
        return []

    def valley(a: int, b: int) -> int:
        seg = sm[a:b + 1]
        low = np.flatnonzero(seg <= seg.min() * (1 + 1e-9) + 1e-12)
        return a + int(low[len(low) // 2])

    def masses(pk: List[int]) -> Tuple[List[float], List[float]]:
        """The weight and the number of readings of each mode (between the valleys that bound it)."""
        cuts = [0] + [valley(a, b) for a, b in zip(pk[:-1], pk[1:])] + [len(hist)]
        return ([float(hist[cuts[k]:cuts[k + 1]].sum()) for k in range(len(pk))], [float(seen[cuts[k]:cuts[k + 1]].sum()) for k in range(len(pk))])

    while len(peaks) > 1:
        worst, drop = 0.0, None
        for a, b in zip(peaks[:-1], peaks[1:]):                    # neighbouring modes that are too close or not separated by a valley
            lower = a if sm[a] <= sm[b] else b
            depth = float(sm[a:b + 1].min() / max(min(sm[a], sm[b]), 1e-12))
            close = (centres[b] - centres[a]) < min_sep
            score = 2.0 if close else depth
            if (close or depth > MIN_VALLEY_DEPTH) and score >= worst:
                worst, drop = score, lower
        if drop is None:
            m, c = masses(peaks)
            thin = [i for i in range(len(peaks)) if m[i] < min_share * total or c[i] < MIN_OBSERVATIONS]      # (a smear on an edge, not a state)
            if thin:
                drop = peaks[min(thin, key=lambda i: m[i])]
            elif len(peaks) > max_states:
                drop = peaks[int(np.argmin(m))]
        if drop is None:
            break
        peaks.remove(drop)
    if len(peaks) < 2:
        return []
    return [float(10 ** centres[valley(a, b)]) for a, b in zip(peaks[:-1], peaks[1:])]


# ===================================================================================================== results
@dataclass
class StatePeriod:
    """One stay in a state: ``state`` (index into ``PowerStates.states``), the time span and its exact statistics."""
    state: int
    t_start_ns: int
    t_end_ns: int
    start_idx: int
    end_idx: int
    run: int
    n_valid: int
    mean_ua: float
    charge_uc: float
    duration_s: float
    exact: bool = True
    min_ua: float = math.nan             # the exact extremes and the sum of squared deviations of its samples (``exact`` periods only)
    max_ua: float = math.nan
    m2: float = 0.0


@dataclass
class StateInfo:
    """One state of the device. Currents in uA, times in s, charge in uC, energy in uJ (None without a supply voltage)."""
    index: int
    name: str
    low_ua: float                      # the thresholds around it (0 / inf for the lowest / highest state)
    high_ua: float
    mean_ua: float = 0.0
    min_ua: float = 0.0
    max_ua: float = 0.0
    std_ua: float = 0.0
    time_s: float = 0.0
    time_share: float = 0.0
    charge_uc: float = 0.0
    charge_share: float = 0.0
    energy_uj: Optional[float] = None
    energy_share: Optional[float] = None
    visits: int = 0
    dwell_mean_s: float = 0.0
    dwell_min_s: float = 0.0
    dwell_max_s: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {"index": self.index, "name": self.name, "low": self.low_ua * 1e-6, "high": None if math.isinf(self.high_ua) else self.high_ua * 1e-6,
                "mean": self.mean_ua * 1e-6, "min": self.min_ua * 1e-6, "max": self.max_ua * 1e-6, "std": self.std_ua * 1e-6,
                "time": self.time_s, "time_share": self.time_share, "charge": self.charge_uc * 1e-6, "charge_share": self.charge_share,
                "energy": None if self.energy_uj is None else self.energy_uj * 1e-6, "energy_share": self.energy_share,
                "visits": self.visits, "dwell_mean": self.dwell_mean_s, "dwell_min": self.dwell_min_s, "dwell_max": self.dwell_max_s}


@dataclass
class PowerStates:
    """The states of a window, lowest current first, the periods they were found in and how the device moves between them (``transitions[i][j]``
    counts the changes from state i to state j)."""
    states: List[StateInfo]
    periods: List[StatePeriod]
    thresholds_ua: List[float]
    transitions: List[List[int]]
    duration_s: float
    mean_ua: float
    charge_uc: float
    voltage_mv: Optional[float] = None
    auto_thresholds: bool = True
    note: str = ""

    @property
    def energy_uj(self) -> Optional[float]:
        return None if self.voltage_mv is None else self.charge_uc * self.voltage_mv / 1000.0

    def to_dict(self, periods: bool = True) -> Dict[str, Any]:
        """The result in SI units (A, C, J, s, V) with plain Python numbers."""
        out: Dict[str, Any] = {
            "thresholds": [t * 1e-6 for t in self.thresholds_ua], "auto_thresholds": self.auto_thresholds, "duration": self.duration_s,
            "mean": self.mean_ua * 1e-6, "charge": self.charge_uc * 1e-6, "energy": None if self.energy_uj is None else self.energy_uj * 1e-6,
            "voltage": None if self.voltage_mv is None else self.voltage_mv / 1000.0, "note": self.note,
            "states": [s.to_dict() for s in self.states], "transitions": [list(map(int, row)) for row in self.transitions]}
        if periods:
            out["periods"] = [{"state": p.state, "t": p.t_start_ns / 1e9, "end": p.t_end_ns / 1e9, "mean": p.mean_ua * 1e-6, "charge": p.charge_uc * 1e-6,
                               "duration": p.duration_s} for p in self.periods]
        return out


def default_names(k: int) -> List[str]:
    if k == 1:
        return ["level"]
    if k == 2:
        return ["sleep", "active"]
    return [f"S{i}" + (" (lowest)" if i == 0 else " (highest)" if i == k - 1 else "") for i in range(k)]


# ===================================================================================================== the analysis
def _fill(y: np.ndarray) -> Optional[np.ndarray]:
    """``y`` with each NaN (no valid sample) replaced by the value before it (the first ones by the first valid value); None when all are NaN."""
    ok = np.isfinite(y)
    if not ok.any():
        return None
    if ok.all():
        return y
    idx = np.where(ok, np.arange(len(y)), 0)
    np.maximum.accumulate(idx, out=idx)
    out = y[idx]
    out[: int(np.argmax(ok))] = y[int(np.argmax(ok))]
    return out


def analyze(stream: PowerStream, t0_ns: float, t1_ns: float, *, max_states: int = 6, min_ratio: float = 1.25, min_duration_s: float = 0.0005,
            thresholds_ua: Optional[Sequence[float]] = None, voltage_mv: Optional[float] = None, names: Optional[Sequence[str]] = None,
            max_points: int = 3_000_000, cancel: Optional[Callable[[], bool]] = None) -> Optional[PowerStates]:
    """The power states of [t0, t1] of a stream (see the module doc). ``thresholds_ua`` fixes the boundaries between the states (ascending uA) instead
    of finding them; ``min_duration_s`` is the shortest stay that counts; ``voltage_mv`` is the supply for energies (default: the stream's, if
    known); ``names`` label the states, lowest current first. None when the window holds no samples."""
    series = window_series(stream, t0_ns, t1_ns, max_points, cancel)
    if not series:
        return None
    allv = np.concatenate([s[4] for s in series])
    alln = np.concatenate([s[5] for s in series])
    auto = thresholds_ua is None
    thr = (find_thresholds(allv, alln, max_states=min(int(max_states), MAX_STATES), min_ratio=float(min_ratio)) if auto
           else sorted(float(t) for t in thresholds_ua if t > 0))
    dt_s = 1.0 / stream.rate_hz
    volt = voltage_mv if voltage_mv is not None else stream.voltage_mv
    while True:
        k = len(thr) + 1
        periods = _periods(stream, series, thr, min_duration_s, dt_s, cancel)
        if periods is None:
            return None
        used = {p.state for p in periods}
        if not auto or len(used) == k or not periods:
            break
        # a level whose every stay was shorter than ``min_duration_s`` is no state: it joins its neighbour (drop the boundary that made it)
        empty = min(i for i in range(k) if i not in used)
        thr = thr[:max(0, empty - 1)] + thr[empty:] if empty > 0 else thr[1:]
    if not periods:
        return None
    bounds_ua = [0.0] + thr + [math.inf]
    periods.sort(key=lambda p: p.t_start_ns)
    return _summarise(periods, thr, bounds_ua, k, volt, auto, names)


def _periods(stream: PowerStream, series: List[tuple], thr: List[float], min_duration_s: float, dt_s: float,
             cancel: Optional[Callable[[], bool]]) -> Optional[List[StatePeriod]]:
    """Cut the series into stays in the states bounded by ``thr`` (ascending uA); None when ``cancel`` said stop."""
    periods: List[StatePeriod] = []
    for ri, run, base_idx, unit, y, n in series:
        if cancel is not None and cancel():
            return None
        y = _fill(y)
        if y is None:
            continue
        state = np.searchsorted(np.asarray(thr), y, side="right").astype(np.int8) if thr else np.zeros(len(y), dtype=np.int8)
        state = _enforce_min_duration(state, max(1, int(round(min_duration_s * stream.rate_hz / unit))))
        d = np.flatnonzero(np.diff(state)) + 1
        starts = np.concatenate(([0], d))
        ends = np.concatenate((d, [len(state)]))
        exact_ok = len(starts) <= EXACT_LIMIT
        edges = [base_idx + int(s) * unit for s in starts] + [base_idx + int(ends[-1]) * unit]
        if unit > 1 and exact_ok:
            for j in range(1, len(starts)):
                a, b = int(state[starts[j - 1]]), int(state[starts[j]])
                edges[j] = _refine_boundary(stream, edges[j], unit, b > a, thr[min(a, b)])
        for j, (s, e) in enumerate(zip(starts, ends)):
            a_idx, b_idx = edges[j], edges[j + 1]
            if b_idx <= a_idx:
                continue
            m2, mn, mx = 0.0, math.nan, math.nan
            if exact_ok:
                nv, mean, m2, mn, mx, _nt, _tr = stream.stats_idx(a_idx, b_idx)
            else:
                seg = y[s:e]
                w = n[s:e] if unit > 1 else np.isfinite(seg).astype(np.float64)
                nv = float(w.sum())
                mean = float(np.nansum(seg * w) / nv) if nv else float("nan")
            if nv <= 0:
                continue
            periods.append(StatePeriod(int(state[s]), int(run.index_to_time(a_idx, stream.dt_ns)), int(run.index_to_time(max(a_idx, b_idx - 1), stream.dt_ns)),
                                       a_idx, b_idx, ri, int(nv), float(mean), float(mean * nv * dt_s), (b_idx - a_idx) * dt_s, exact_ok, float(mn),
                                       float(mx), float(m2)))
    return periods


def _summarise(periods: List[StatePeriod], thr: List[float], bounds_ua: List[float], k: int, volt: Optional[float], auto: bool,
               names: Optional[Sequence[str]]) -> PowerStates:
    labels = list(names) if names is not None else default_names(k)
    if len(labels) != k:
        labels = labels[:k] + default_names(k)[len(labels):k]
    states = [StateInfo(i, labels[i], bounds_ua[i], bounds_ua[i + 1]) for i in range(k)]
    total_t = sum(p.duration_s for p in periods)
    total_q = sum(p.charge_uc for p in periods)
    moments: Dict[int, List[Tuple[float, float, float]]] = {i: [] for i in range(k)}
    for p in periods:
        st = states[p.state]
        st.time_s += p.duration_s
        st.charge_uc += p.charge_uc
        st.visits += 1
        st.dwell_min_s = p.duration_s if st.visits == 1 else min(st.dwell_min_s, p.duration_s)
        st.dwell_max_s = max(st.dwell_max_s, p.duration_s)
        lo, hi = (p.min_ua, p.max_ua) if p.exact and math.isfinite(p.min_ua) else (p.mean_ua, p.mean_ua)
        st.min_ua = lo if st.visits == 1 else min(st.min_ua, lo)
        st.max_ua = hi if st.visits == 1 else max(st.max_ua, hi)
        if p.exact:
            moments[p.state].append((float(p.n_valid), p.mean_ua, p.m2))
    for st in states:
        if st.time_s > 0:
            st.mean_ua = st.charge_uc / st.time_s
            st.dwell_mean_s = st.time_s / st.visits
            parts = moments[st.index]
            n_all = sum(n for n, _m, _s in parts)
            if n_all > 1:
                m_all = sum(n * m for n, m, _s in parts) / n_all
                st.std_ua = math.sqrt(max(0.0, (sum(s2 + n * (m - m_all) ** 2 for n, m, s2 in parts)) / n_all))
        st.time_share = st.time_s / total_t if total_t > 0 else 0.0
        st.charge_share = st.charge_uc / total_q if total_q > 0 else 0.0
        if volt is not None:
            st.energy_uj = st.charge_uc * volt / 1000.0
            st.energy_share = st.charge_share
    trans = [[0] * k for _ in range(k)]
    for a, b in zip(periods[:-1], periods[1:]):
        if a.run == b.run and a.state != b.state:
            trans[a.state][b.state] += 1
    note = "" if k > 1 else "One current level: the device does not change state in this window."
    return PowerStates(states, periods, list(thr), trans, total_t, total_q / total_t if total_t > 0 else 0.0, total_q, volt, auto, note)


# ===================================================================================================== battery life
def battery_life(current_a: float, capacity_mah: float, usable: float = 1.0, self_discharge_pct_year: float = 0.0) -> Dict[str, float]:
    """How long ``capacity_mah`` lasts at an average ``current_a`` (amperes): ``usable`` is the share of the capacity that can be drawn (0 .. 1), the
    self-discharge (percent of the capacity per year) is counted as a constant extra current. Returns ``hours``, ``days``, ``years`` and the figures
    used. ``ValueError`` for a capacity or a current that makes no sense."""
    if not capacity_mah > 0:
        raise ValueError("the capacity is a number of mAh above 0")
    if not 0 < usable <= 1:
        raise ValueError("the usable share of the capacity is above 0 and at most 1")
    if self_discharge_pct_year < 0:
        raise ValueError("the self-discharge cannot be negative")
    sd_a = capacity_mah * 3.6 * (self_discharge_pct_year / 100.0) / YEAR_S
    total = float(current_a) + sd_a
    if not total > 0:
        raise ValueError("the average current is not above 0, so the battery would last for ever")
    seconds = capacity_mah * 3.6 * usable / total
    return {"hours": seconds / 3600.0, "days": seconds / 86400.0, "years": seconds / YEAR_S, "current": float(current_a), "self_discharge_current": sd_a,
            "capacity_mah": float(capacity_mah), "usable": float(usable)}


def _state_list(states: Union[PowerStates, Dict[str, Any], Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """The states as dicts in SI units, whatever was handed in (a ``PowerStates``, its ``to_dict()`` or its list of states)."""
    if isinstance(states, PowerStates):
        return [s.to_dict() for s in states.states]
    if isinstance(states, dict):
        return list(states["states"])
    return list(states)


def _pick(states: List[Dict[str, Any]], key) -> int:
    if isinstance(key, int) and 0 <= key < len(states):
        return key
    for s in states:
        if key == s["name"] or key == s["index"]:
            return int(s["index"])
    raise ValueError(f"there is no state {key!r}; the states are {', '.join(repr(s['name']) for s in states)}")


def what_if(states: Union[PowerStates, Dict[str, Any], Sequence[Dict[str, Any]]], time: Optional[Dict[Any, float]] = None,
            current: Optional[Dict[Any, float]] = None, fixed_cycle: bool = True, capacity_mah: Optional[float] = None, usable: float = 1.0,
            self_discharge_pct_year: float = 0.0) -> Dict[str, Any]:
    """What the average current becomes when states change: ``time`` and ``current`` map a state (its name or index) to a factor - ``{"S3": 0.5}``
    halves the time spent there (or the current drawn). With ``fixed_cycle`` (default) the total time stays the same: what a state loses or gains
    comes from or goes to the lowest-current state (the device sleeps longer when it transmits less), which then cannot have a factor of its own; without
    it the total time changes. Returns ``mean_before`` / ``mean_after`` (A), ``change_pct``, the new time shares and - with ``capacity_mah`` - the battery
    lives and their change."""
    rows = _state_list(states)
    if not rows:
        raise ValueError("there are no states")
    tf = {_pick(rows, k): float(v) for k, v in (time or {}).items()}
    cf = {_pick(rows, k): float(v) for k, v in (current or {}).items()}
    if any(v < 0 for v in list(tf.values()) + list(cf.values())):
        raise ValueError("a factor cannot be negative")
    t0 = [float(r["time"]) for r in rows]
    i0 = [float(r["mean"]) for r in rows]
    total = sum(t0)
    if not total > 0:
        raise ValueError("the states hold no time")
    base = int(np.argmin(i0))
    t1 = [t0[i] * tf.get(i, 1.0) for i in range(len(rows))]
    if fixed_cycle:
        if base in tf:
            raise ValueError(f"with fixed_cycle the lowest state ({rows[base]['name']!r}) takes up what the others change: give it no factor (or use fixed_cycle=False)")
        t1[base] = total - sum(t1[i] for i in range(len(rows)) if i != base)
        if t1[base] < 0:
            raise ValueError("the other states would need more time than the whole cycle has")
    i1 = [i0[i] * cf.get(i, 1.0) for i in range(len(rows))]
    before = sum(t * i for t, i in zip(t0, i0)) / total
    t_after = sum(t1)
    after = sum(t * i for t, i in zip(t1, i1)) / t_after
    out: Dict[str, Any] = {"mean_before": before, "mean_after": after, "change_pct": (after / before - 1.0) * 100.0 if before else 0.0,
                           "time_shares": [t / t_after for t in t1], "time_shares_before": [t / total for t in t0], "fixed_cycle": bool(fixed_cycle)}
    if capacity_mah is not None:
        a = battery_life(before, capacity_mah, usable, self_discharge_pct_year)
        b = battery_life(after, capacity_mah, usable, self_discharge_pct_year)
        out.update(life_before_days=a["days"], life_after_days=b["days"], life_change_pct=(b["days"] / a["days"] - 1.0) * 100.0)
    return out


def compare(a: Union[PowerStates, Dict[str, Any]], b: Union[PowerStates, Dict[str, Any]], tolerance: float = 1.5, capacity_mah: Optional[float] = None,
            usable: float = 1.0, self_discharge_pct_year: float = 0.0) -> Dict[str, Any]:
    """Two analyses side by side, state by state. States match when their currents are within the factor ``tolerance`` of each other (the closest
    pairs first); a state with no partner is listed on its own. Each row has the currents, the time shares and the contribution of the state to the
    average current - ``time_share * mean`` - with their changes from A to B; the totals have the average current and, with a supply voltage, the power
    and, with ``capacity_mah``, the battery life. ``headline`` says it in a sentence."""
    da = a.to_dict(periods=False) if isinstance(a, PowerStates) else a
    db = b.to_dict(periods=False) if isinstance(b, PowerStates) else b
    if tolerance < 1:
        raise ValueError("the tolerance is a factor of 1 or more")
    sa, sb = list(da["states"]), list(db["states"])
    pairs: List[Tuple[Optional[int], Optional[int]]] = []
    cand = sorted(((abs(math.log(max(x["mean"], 1e-15) / max(y["mean"], 1e-15))), i, j) for i, x in enumerate(sa) for j, y in enumerate(sb)))
    used_a, used_b = set(), set()
    for dist, i, j in cand:
        if dist <= math.log(tolerance) and i not in used_a and j not in used_b:
            pairs.append((i, j))
            used_a.add(i)
            used_b.add(j)
    pairs += [(i, None) for i in range(len(sa)) if i not in used_a] + [(None, j) for j in range(len(sb)) if j not in used_b]

    def mean_of(x: Optional[Dict[str, Any]]) -> Optional[float]:
        return None if x is None else x["mean"]

    def contribution(x: Optional[Dict[str, Any]]) -> float:
        return 0.0 if x is None else x["time_share"] * x["mean"]

    def pct(x: Optional[float], y: Optional[float]) -> Optional[float]:
        return None if x is None or y is None or x == 0 else (y / x - 1.0) * 100.0
    rows = []
    for i, j in sorted(pairs, key=lambda p: (mean_of(sa[p[0]]) if p[0] is not None else mean_of(sb[p[1]]))):
        x, y = (sa[i] if i is not None else None), (sb[j] if j is not None else None)
        ca, cb = contribution(x), contribution(y)
        rows.append({"a": None if x is None else x["name"], "b": None if y is None else y["name"], "a_mean": mean_of(x), "b_mean": mean_of(y),
                     "mean_change_pct": pct(mean_of(x), mean_of(y)), "a_time_share": None if x is None else x["time_share"],
                     "b_time_share": None if y is None else y["time_share"], "a_contribution": ca, "b_contribution": cb, "contribution_change": cb - ca,
                     "contribution_change_pct": pct(ca, cb) if ca else None})
    ma, mb = float(da["mean"]), float(db["mean"])
    out: Dict[str, Any] = {"rows": rows, "a_mean": ma, "b_mean": mb, "mean_change_pct": pct(ma, mb), "a_duration": da["duration"], "b_duration": db["duration"],
                           "tolerance": float(tolerance)}
    va, vb = da.get("voltage"), db.get("voltage")
    if va is not None and vb is not None:
        out.update(a_power=ma * va, b_power=mb * vb, power_change_pct=pct(ma * va, mb * vb))
    parts = []
    if out["mean_change_pct"] is not None:
        d = out["mean_change_pct"]
        parts.append(f"B draws {abs(d):.1f} % {'less' if d < 0 else 'more'} average current than A ({ma * 1e3:.4g} mA -> {mb * 1e3:.4g} mA)" if abs(d) >= 0.05
                     else f"A and B draw the same average current ({ma * 1e3:.4g} mA)")
    if capacity_mah is not None and ma > 0 and mb > 0:
        la, lb = battery_life(ma, capacity_mah, usable, self_discharge_pct_year), battery_life(mb, capacity_mah, usable, self_discharge_pct_year)
        out.update(a_life_days=la["days"], b_life_days=lb["days"], life_change_pct=(lb["days"] / la["days"] - 1.0) * 100.0)
        parts.append(f"battery life {la['days']:.4g} d -> {lb['days']:.4g} d")
    big = max(rows, key=lambda r: abs(r["contribution_change"]), default=None)
    if big is not None and big["contribution_change"] != 0:
        if big["a"] is None:
            parts.append(f"B has a state that A has not: {big['b']} adds {big['b_contribution'] * 1e3:.4g} mA to the average")
        elif big["b"] is None:
            parts.append(f"A's {big['a']} is gone in B (it was {big['a_contribution'] * 1e3:.4g} mA of A's average)")
        else:
            parts.append(f"the biggest change is in {big['b']}: {big['a_contribution'] * 1e3:.4g} mA -> {big['b_contribution'] * 1e3:.4g} mA of the average")
    out["headline"] = "; ".join(parts) + "." if parts else "Nothing to compare."
    return out
