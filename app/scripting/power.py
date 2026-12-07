"""Power analysis: the states a device runs in, what each costs, how long a battery lasts and what would change - for a script (the *Power States*
card shows the same live).

``states`` finds the distinct currents of a PPK2 / Arc window - sleep, listen, transmit ... - the stays in each and, per state, the time, charge and
energy share, the visits and their length. ``battery_life`` turns an average current into days, ``what_if`` asks what a shorter or cheaper state would
save, ``compare`` lines two analyses up state by state (two firmware versions, two settings, two devices, or two recordings). Currents are in amperes,
charges in coulombs, energies in joules, times in seconds, like ``PowerSource.stats``.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional, Sequence, Union

from ..analysis import event_energy as _ee
from ..analysis import power_cycle as _pc
from ..analysis import power_states as _ps
from .channels import Channel
from .events import EventInfo, events as _events
from .runtime import ScriptError, current_host


def _stream(host, source, session):
    sess = host.ctx.session(getattr(session, "id", session))
    if sess is None:
        raise ScriptError(f"there is no session {session!r}; \"live\" or the id of an opened recording (ampersift.recording.open)")
    ids = list(sess.stream_ids())
    sid = source.source if isinstance(source, Channel) else getattr(source, "id", None) or str(source)
    if sid not in ids:
        sid = next((i for i in ids if sess.source_name(i) == source), sid)
    if sid not in ids:
        have = ", ".join(sess.source_name(i) for i in ids) or "none"
        raise ScriptError(f"{source!r} has no current in {'the live session' if sess.id == 'live' else sess.name}; the sources that have are: {have}")
    return sess.id, sid, host.ctx.stream((sess.id, sid))


def states(source, seconds: Optional[float] = None, t0: Optional[float] = None, t1: Optional[float] = None, session="live", max_states: int = 6,
           min_ratio: float = 1.25, min_duration: float = 0.0005, thresholds: Optional[Sequence[float]] = None, voltage: Optional[float] = None,
           names: Optional[Sequence[str]] = None, periods: bool = True) -> Optional[Dict[str, Any]]:
    """The power states of a window of a PPK2 / Otii Arc (a device, its name or id, or its ``Channel``): the last ``seconds`` of samples, or
    ``t0`` .. ``t1`` (seconds on the session timeline), by default everything retained; ``session`` is ``"live"`` or an opened recording (its id or
    ``Recording``). The distinct levels of the current are found automatically - at most ``max_states``, at least ``min_ratio`` times apart - or given as
    boundaries in amperes (``thresholds=[1e-3, 10e-3]`` makes three states); stays shorter than ``min_duration`` s are absorbed by their neighbours;
    ``voltage`` (V) is the supply for the energies (default: the one the source is known to supply, else energies are None); ``names`` label the states,
    lowest current first. Returns a dict - ``states`` (lowest current first: ``name``, ``mean`` / ``min`` / ``max`` / ``std`` in A, ``low`` / ``high``
    boundaries, ``time`` (s) and ``time_share``, ``charge`` (C) and ``charge_share``, ``energy`` (J) and ``energy_share``, ``visits``, ``dwell_mean`` /
    ``dwell_min`` / ``dwell_max`` (s)), ``transitions`` (``[i][j]`` counts the changes from state i to state j), ``thresholds``, ``duration``, ``mean`` (A),
    ``charge``, ``energy``, ``voltage``, ``note`` and - unless ``periods=False`` - ``periods`` (each: ``state`` (index), ``t``, ``end`` (s), ``mean`` (A),
    ``charge`` (C), ``duration`` (s)). None without samples."""
    host = current_host()
    sess, sid, st = _stream(host, source, session)
    rng = st.time_range()
    if rng is None:
        return None
    if seconds is not None:
        a, b = rng[1] - int(float(seconds) * 1e9), rng[1]
    else:
        a, b = (rng[0] if t0 is None else int(float(t0) * 1e9)), (rng[1] if t1 is None else int(float(t1) * 1e9))
    if not 2 <= int(max_states) <= _ps.MAX_STATES:
        raise ScriptError(f"max_states is between 2 and {_ps.MAX_STATES}")
    if not float(min_ratio) > 1.0:
        raise ScriptError("min_ratio is a factor above 1 (1.25: levels must differ by 25 %)")
    if thresholds is not None and (not len(thresholds) or any(not float(t) > 0 for t in thresholds)):
        raise ScriptError("thresholds are boundaries in amperes above 0, e.g. [1e-3, 10e-3]")
    res = _ps.analyze(st, a, b, max_states=int(max_states), min_ratio=float(min_ratio), min_duration_s=float(min_duration),
                      thresholds_ua=None if thresholds is None else [float(t) * 1e6 for t in thresholds],
                      voltage_mv=None if voltage is None else float(voltage) * 1000.0, names=names)
    return None if res is None else res.to_dict(periods=bool(periods))


def battery_life(current: Union[float, Dict[str, Any]], capacity_mah: float, usable: float = 1.0, self_discharge: float = 0.0) -> Dict[str, float]:
    """How long a battery of ``capacity_mah`` lasts at an average ``current`` (amperes, or a dict that has ``mean`` such as ``states`` or
    ``PowerSource.stats`` return). ``usable`` is the share of the capacity that can be drawn (0 .. 1, default all of it), ``self_discharge`` the percent of
    the capacity lost per year (counted as an extra constant current). Returns ``hours``, ``days``, ``years``, ``current`` and ``self_discharge_current``
    (A), ``capacity_mah`` and ``usable``."""
    current_host()
    amps = current["mean"] if isinstance(current, dict) else current
    try:
        return _ps.battery_life(float(amps), float(capacity_mah), float(usable), float(self_discharge))
    except (TypeError, ValueError) as exc:
        raise ScriptError(str(exc)) from None


def what_if(analysis: Union[Dict[str, Any], Sequence[Dict[str, Any]]], time: Optional[Dict[Any, float]] = None, current: Optional[Dict[Any, float]] = None,
            fixed_cycle: bool = True, capacity_mah: Optional[float] = None, usable: float = 1.0, self_discharge: float = 0.0) -> Dict[str, Any]:
    """What the average current - and the battery life - would become if states changed. ``analysis`` is what ``states`` returned; ``time`` and
    ``current`` map a state (its name, or its number from 0 for the lowest) to a factor: ``time={"S2 (highest)": 0.5}`` halves the time spent there,
    ``current={"sleep": 0.8}`` cuts the current drawn there by 20 %. With ``fixed_cycle`` (default) the total time stays the same: the time one state gains or
    loses comes from or goes to the lowest state (the device sleeps longer when it transmits less), which then takes no factor of its own; without it the
    cycle gets longer or shorter. Returns ``mean_before`` / ``mean_after`` (A), ``change_pct``, ``time_shares`` (after) and ``time_shares_before`` and - with
    ``capacity_mah`` - ``life_before_days``, ``life_after_days`` and ``life_change_pct``."""
    current_host()
    try:
        return _ps.what_if(analysis, time, current, fixed_cycle, capacity_mah, float(usable), float(self_discharge))
    except (TypeError, ValueError) as exc:
        raise ScriptError(str(exc)) from None


def compare(a: Dict[str, Any], b: Dict[str, Any], tolerance: float = 1.5, capacity_mah: Optional[float] = None, usable: float = 1.0,
            self_discharge: float = 0.0) -> Dict[str, Any]:
    """Two ``states`` analyses side by side, state by state (A the reference, B the change). States pair when their currents are within the factor
    ``tolerance``; one without a partner is listed alone. Returns ``rows`` (each: ``a`` and ``b`` the state names, ``a_mean`` / ``b_mean`` (A) and
    ``mean_change_pct``, ``a_time_share`` / ``b_time_share``, ``a_contribution`` / ``b_contribution`` - the part of the average current that state makes -
    and ``contribution_change`` (A) and ``contribution_change_pct``), the totals ``a_mean``, ``b_mean``, ``mean_change_pct``, with a supply voltage
    ``a_power`` / ``b_power`` (W) and ``power_change_pct``, with ``capacity_mah`` ``a_life_days`` / ``b_life_days`` / ``life_change_pct``, and ``headline``: the
    result in a sentence."""
    current_host()
    try:
        return _ps.compare(a, b, float(tolerance), capacity_mah, float(usable), float(self_discharge))
    except (TypeError, KeyError, ValueError) as exc:
        raise ScriptError(f"cannot compare: {exc}" if isinstance(exc, KeyError) else str(exc)) from None


def event_energy(source, events=None, label: Optional[str] = None, kinds="pattern", regex: bool = False, pre: float = 0.0, post: float = 0.05,
                 until_next: bool = False, baseline=None, seconds: Optional[float] = None, t0: Optional[float] = None, t1: Optional[float] = None,
                 session="live", voltage: Optional[float] = None, limit: int = 20000) -> Optional[Dict[str, Any]]:
    """What each occurrence of an event costs: the charge and energy of the current around it. ``source`` is a PPK2 / Otii Arc as for ``states``. The events
    are ``events`` - a list of ``EventInfo`` (``ampersift.events``), of times in seconds or of ``(time, label)`` - or, by default, the events of ``kinds`` (a name
    or a list: ``"pattern"`` is a UART line a ``rules`` pattern matched, ``"marker"``, ``"annotation"``, ``"edge"``, ``"external"``) whose label contains ``label``
    (a regular expression with ``regex``) in the window (``seconds``, or ``t0`` .. ``t1``, as for ``states``) of ``session``. Each event's window is ``pre``
    seconds before it to ``post`` seconds after it - a line printed when the transmission ends wants ``pre``, one printed when it starts wants ``post`` - or,
    with ``until_next``, from ``pre`` before it to ``pre`` before the next event. ``baseline`` is the current taken away for the ``net_*`` figures: amperes,
    ``"auto"`` (the mean current of the lowest power state of the window: the sleep floor) or None (nothing). ``voltage`` (V) is the supply for the energies
    (default: the one the source is known to supply, else energies are None). Returns ``events`` - per event ``t``, ``label``, ``source``, ``start``, ``end``,
    ``duration`` (s), ``mean`` / ``peak`` (A), ``charge`` (C), ``energy`` (J), ``net_charge``, ``net_energy`` - ``summary`` (``n`` and, for ``charge``,
    ``net_charge``, ``energy``, ``net_energy`` and ``duration``: ``mean``, ``std``, ``min``, ``max``, ``total``), ``baseline`` (A) and ``voltage`` (V); None
    without samples. ``ScriptError`` when more than ``limit`` events match."""
    host = current_host()
    sess, sid, st = _stream(host, source, session)
    rng = st.time_range()
    if rng is None:
        return None
    if seconds is not None:
        a, b = rng[1] - int(float(seconds) * 1e9), rng[1]
    else:
        a, b = (rng[0] if t0 is None else int(float(t0) * 1e9)), (rng[1] if t1 is None else int(float(t1) * 1e9))
    if float(pre) < 0 or float(post) < 0 or (float(pre) == 0 and float(post) == 0 and not until_next):
        raise ScriptError("pre and post are seconds, 0 or more, and not both 0 (the window of an event needs some length)")
    found = []
    if events is None:
        rx = re.compile(label if regex else re.escape(label)) if label else None
        for e in _events(kinds, since=a / 1e9, until=b / 1e9, session=sess, limit=int(limit) + 1):
            if rx is None or rx.search(e.label):
                found.append((int(e.t * 1e9), e.label, e.source))
    else:
        for e in events:
            if isinstance(e, EventInfo):
                found.append((int(e.t * 1e9), e.label, e.source))
            elif isinstance(e, (tuple, list)) and len(e) == 2:
                found.append((int(float(e[0]) * 1e9), str(e[1]), ""))
            else:
                try:
                    found.append((int(float(e) * 1e9), "", ""))
                except (TypeError, ValueError):
                    raise ScriptError(f"an event is an EventInfo, a time in seconds or (time, label), not {e!r}") from None
    if len(found) > int(limit):
        raise ScriptError(f"{len(found)} events match; narrow the window or the label, or raise limit (now {int(limit)})")
    volt = None if voltage is None else float(voltage) * 1000.0
    base: Optional[float]
    if baseline is None:
        base = None
    elif baseline == "auto":
        base = _ee.baseline_ua(st, a, b, volt)
    else:
        try:
            base = float(baseline) * 1e6
        except (TypeError, ValueError):
            raise ScriptError("baseline is a current in amperes, \"auto\" or None") from None
    costs = _ee.event_costs(st, found, pre_s=float(pre), post_s=float(post), until_next=bool(until_next), limit_ns=b, voltage_mv=volt, baseline=base)
    vv = volt if volt is not None else st.voltage_mv
    return {"events": [c.to_dict() for c in costs], "summary": _ee.summarize(costs), "baseline": None if base is None else base * 1e-6,
            "voltage": None if vv is None else vv / 1000.0}


def cycle(source, seconds: Optional[float] = None, t0: Optional[float] = None, t1: Optional[float] = None, session="live", events=None, label: Optional[str] = None,
          kinds="pattern", regex: bool = False, merge: float = 0.05, pre: float = 0.0, bins: int = 200, voltage: Optional[float] = None, max_states: int = 6,
          min_ratio: float = 1.25, min_duration: float = 0.0005) -> Optional[Dict[str, Any]]:
    """The duty cycle of a device that wakes up again and again: how often, how steady, and what one average cycle looks like and costs. ``source`` and the
    window are as for ``states``. The wake-ups are the times of ``events`` / of the events of ``kinds`` whose ``label`` matches (as for ``event_energy``), or - by
    default - found in the power states of the window: each run of stays above the lowest state, runs closer than ``merge`` s joined. Each cycle runs from
    ``pre`` s before a wake-up to ``pre`` s before the next. Returns ``period`` (s, the median interval), ``interval`` (``n`` wake-ups, ``period``, ``mean``, ``std``,
    ``min``, ``max``, ``jitter_pp`` (s) and ``drift_ppm`` - the straight-line change of the interval per cycle), ``cycles`` (per cycle ``t``, ``interval``, ``duration``,
    ``active`` (s awake), ``charge`` (C), ``mean`` / ``peak`` (A), ``energy`` (J)), ``n``, the spread over the cycles (``mean``, ``std``, ``min``, ``max``) of
    ``charge``, ``mean``, ``peak``, ``active`` and ``energy`` (None without a voltage), ``average_current`` (A), ``duty`` (the share of the cycle awake) and
    ``profile``, the average cycle on ``bins`` points: ``t`` (s from the wake-up) and, across the cycles, ``mean``, ``low``, ``high`` and ``std`` (A). With fewer than 3
    wake-ups there is no cycle: ``n`` is 0, ``profile`` None and ``note`` says so. None without samples."""
    host = current_host()
    sess, sid, st = _stream(host, source, session)
    rng = st.time_range()
    if rng is None:
        return None
    if seconds is not None:
        a, b = rng[1] - int(float(seconds) * 1e9), rng[1]
    else:
        a, b = (rng[0] if t0 is None else int(float(t0) * 1e9)), (rng[1] if t1 is None else int(float(t1) * 1e9))
    if not float(merge) >= 0 or not float(pre) >= 0 or not 20 <= int(bins) <= 5000:
        raise ScriptError("merge and pre are seconds, 0 or more; bins is between 20 and 5000")
    volt = None if voltage is None else float(voltage) * 1000.0
    if events is None and label is None:
        res = _ps.analyze(st, a, b, max_states=int(max_states), min_ratio=float(min_ratio), min_duration_s=float(min_duration), voltage_mv=volt)
        if res is None:
            return None
        wakes = _pc.wakes_from_periods(res.periods, float(merge))
    else:
        found = event_energy(source, events=events, label=label, kinds=kinds, regex=regex, post=1.0, t0=a / 1e9, t1=b / 1e9, session=session, voltage=voltage)
        wakes = [_pc.Wake(int(e["t"] * 1e9), int(e["t"] * 1e9)) for e in (found["events"] if found else [])]
    result = _pc.analyze_cycles(st, wakes, pre_s=float(pre), voltage_mv=volt, bins=int(bins), limit_ns=b)
    if result is None:
        iv = _pc.cycle_intervals([w.t_ns for w in wakes])
        return {"n": 0, "cycles": [], "period": iv["period"], "interval": {k: iv[k] for k in ("n", "period", "mean", "std", "min", "max", "jitter_pp", "drift_ppm")},
                "profile": None, "note": f"{len(wakes)} wake-up(s) in the window: a cycle needs at least {_pc.MIN_CYCLES} (and the data to reach the end of one)"}
    result["note"] = ""
    return result


def _library(host):
    from pathlib import Path
    from ..battery.library import Library
    return Library(user_path=Path(host.ctx.settings.path).parent / "batteries")


def battery_models() -> list:
    """The battery models of the Battery Simulation tab - those that come with the application and your own - as dicts: ``id``, ``name``, ``manufacturer``,
    ``chemistry``, ``capacity_mah``, ``v_nominal`` and ``cutoff_v`` (V), ``temps`` (the temperatures with discharge curves, °C), ``currents_ma`` (the currents with
    curves), ``builtin``, ``usable`` (False when the model has problems) and ``problems``."""
    host = current_host()
    out = []
    for m in _library(host).all():
        problems = m.problems()
        out.append({"id": m.id, "name": m.name, "manufacturer": m.manufacturer, "chemistry": m.chemistry, "capacity_mah": m.get("capacity_mah"), "v_nominal": m.get("v_nominal"),
                    "cutoff_v": m.get("cutoff_v"), "temps": m.temps(), "currents_ma": m.currents_ma(), "builtin": bool(m.builtin), "usable": not problems, "problems": problems})
    return out


def battery_runtime(load, model, temp=23.0, peak: Optional[float] = None, soc: float = 1.0, dut_min_v: float = 0.0, mode: str = "current",
                    power: Optional[float] = None) -> Union[Dict[str, Any], list]:
    """How long a battery of the Battery Simulation tab lasts under a load: its discharge curves at that current and temperature, the voltage drop under
    peaks and the cut-off voltage, not just capacity over current (``battery_life``). ``load`` is the average current in amperes or a dict from ``states`` or
    ``cycle`` (its mean, its highest peak and - for a cycle - how much the cycles differ are used). ``model`` is a model of ``battery_models`` (its ``id`` or
    ``name``). ``temp`` is the temperature in °C - a list gives a list of results - ``peak`` the highest current in amperes (default: from the dict, else the mean),
    ``soc`` the state of charge to start from (0 .. 1), ``dut_min_v`` the lowest voltage the device runs on (the cut-off is the higher of that and the model's).
    ``mode="power"`` is a load that draws the same power whatever the voltage (a regulated device; ``power`` in W, default mean current x nominal voltage), the
    default ``"current"`` the same current. Returns ``seconds``, ``hours``, ``days``, ``years``, the range ``low_days`` .. ``high_days`` (one sigma), ``sigma``
    (relative), ``confidence`` (``high`` / ``medium`` / ``low``), ``reasons`` (what makes it uncertain), ``basis``, ``mean`` and ``peak`` (A), ``temp``, ``soc``,
    ``model`` (name), ``model_id`` and ``capacity_mah``."""
    from ..battery.engine import FOREVER_S, BatteryEngine, LoadProfile
    host = current_host()
    lib = _library(host)
    key = getattr(model, "id", model)
    found = lib.get(str(key)) or next((m for m in lib.all() if m.name.lower() == str(key).lower()), None)
    if found is None:
        names = ", ".join(f"{m.id!r} ({m.name})" for m in lib.all()) or "none"
        raise ScriptError(f"there is no battery model {model!r}; the models are {names}")
    cv, span = 0.0, 1e12
    if isinstance(load, dict):
        if "average_current" in load:                                                  # (a cycle)
            amps, top = float(load["average_current"]), float(load["peak"]["max"])
            m = load["mean"]
            cv = float(m["std"] / m["mean"]) if m and m.get("mean") else 0.0
            span = float(load["n"] * load["period"]) if load.get("period") else 1e12
        elif "states" in load:                                                         # (states)
            amps, top = float(load["mean"]), float(max(s["max"] for s in load["states"]))
            span = float(load.get("duration") or 1e12)
        else:
            raise ScriptError("load is a current in amperes, or what states or cycle returned")
    else:
        try:
            amps, top = float(load), float(load)
        except (TypeError, ValueError):
            raise ScriptError("load is a current in amperes, or what states or cycle returned") from None
    if peak is not None:
        top = float(peak)
    if mode not in ("current", "power"):
        raise ScriptError("mode is \"current\" or \"power\"")
    if not 0.0 <= float(soc) <= 1.0:
        raise ScriptError("soc is between 0 and 1")
    if not amps > 0:
        raise ScriptError("the load current must be above 0")
    temps = list(temp) if isinstance(temp, (list, tuple)) else None
    out = []
    for t in (temps if temps is not None else [temp]):
        try:
            engine = BatteryEngine(found, soc0=float(soc), temp_c=float(t), dut_min_v=float(dut_min_v))
        except ValueError as exc:
            raise ScriptError(str(exc)) from None
        watts = float(power) if power is not None else amps * float(found.get("v_nominal") or 0.0)
        est = engine.estimate(LoadProfile(mean_a=amps, peak_a=max(top, amps), mean_w=watts, mode=mode, cv=cv, span_s=span), temp_c=float(t))
        endless = est.seconds >= FOREVER_S
        out.append({"seconds": None if endless else est.seconds, "hours": None if endless else est.seconds / 3600.0, "days": None if endless else est.seconds / 86400.0,
                    "years": None if endless else est.seconds / (365.25 * 86400.0), "low_days": None if endless else est.low_s / 86400.0,
                    "high_days": None if endless else est.high_s / 86400.0, "sigma": est.sigma, "confidence": est.confidence, "reasons": list(est.reasons), "basis": est.basis,
                    "mean": est.mean_ma * 1e-3, "peak": est.peak_ma * 1e-3, "temp": float(t), "soc": float(soc), "model": found.name, "model_id": found.id,
                    "capacity_mah": found.get("capacity_mah")})
    return out if temps is not None else out[0]
