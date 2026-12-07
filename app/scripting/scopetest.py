"""Scope automation for scripts: limit tests, measurement statistics, setting sweeps and logging - the things a bench or production test of a signal does
over and over (the *Scope Limit Test* card does the limit test live).

``check`` takes some frames of a scope and says whether the signal kept to limits (``freq`` 990 .. 1010 Hz, ``pk2pk`` at least 3 V ...) with the
statistics and margins; ``stats`` gives the mean, spread and extremes of measurements over frames; ``sweep`` steps a setting of the scope (timebase,
range, trigger level ...) and measures at each step; ``log`` writes a measurement to a CSV file every so often. The measurements are the ones of the
Oscilloscope card (``scope.measure``): ``freq``, ``period``, ``pk2pk``, ``amplitude``, ``mean``, ``rms``, ``rise`` ... in V, s, Hz and %.
"""
from __future__ import annotations

import csv
import json
import math
import time
from typing import Any, Dict, List, Optional, Sequence

from .. import __version__
from ..analysis import report_html as _report
from ..analysis import scope_measure as _measure
from ..analysis import scope_tests as _t
from ..analysis import waveform_mask as _wm
from . import devices
from . import reporting
from .paths import resolve_path, writing
from .runtime import ScriptError, ScriptStopped, current_host, note, sleep

DEFAULT_KINDS = ("freq", "period", "pk2pk", "amplitude", "mean", "rms")
CHANNEL_FIELDS = {"range": "range_v", "offset": "offset", "coupling": "coupling", "probe": "probe", "bandwidth": "bandwidth"}
SETTINGS = ("timebase", "per_div", "sample_rate", "trigger_level") + tuple(CHANNEL_FIELDS)


def _limits(spec, channel: str) -> List[_t.Limit]:
    try:
        return _t.parse_limits(spec, channel)
    except ValueError as exc:
        raise ScriptError(str(exc)) from None


def _kinds(kinds) -> List[str]:
    out = list(DEFAULT_KINDS if kinds is None else ([kinds] if isinstance(kinds, str) else kinds))
    bad = [k for k in out if k not in _t.KINDS]
    if bad or not out:
        raise ScriptError(f"unknown measurement(s) {', '.join(map(repr, bad))}; the measurements are {', '.join(_t.KINDS)}" if bad else "there is nothing to measure")
    return out


def _scope(source) -> devices.Scope:
    dev = devices.device(source, "scope")
    if not isinstance(dev, devices.Scope):
        raise ScriptError(f"{dev.name} is not an oscilloscope.")
    return dev


def _frames(source, n: int, timeout: Optional[float]) -> list:
    """The frames to measure: ``source`` is a ``ScopeFrame``, a list of them, or an oscilloscope (a device, its name or id): then the next ``n``."""
    if hasattr(source, "channels") and hasattr(source, "sample_rate"):
        return [source]
    if isinstance(source, (list, tuple)) and source and all(hasattr(f, "channels") for f in source):
        return list(source)
    if int(n) < 1:
        raise ScriptError("frames is a number of frames, 1 or more")
    return _scope(source).capture(int(n), timeout)


def check(source, limits, channel: str = "CH1", frames: int = 1, timeout: Optional[float] = 10.0, each: bool = True) -> Dict[str, Any]:
    """Whether a signal keeps to limits. ``source`` is an oscilloscope (a device, its name or id: the next ``frames`` frames are captured, connecting it
    first when the script allows) or frames you already have (a ``ScopeFrame`` or a list). ``limits`` are tuples ``("freq", 990, 1010)`` (``None``
    leaves a bound out; ``("CH2", "rms", None, 0.5)`` names the channel), dicts ``{"kind": "pk2pk", "min": 3.0}`` or a dict
    ``{"freq": (990, 1010), "pk2pk": (3.0, None)}``; ``channel`` is the default one. With ``each`` (default) a limit holds when it held in every frame, else when
    the mean of the frames is inside it. Returns ``passed`` (every limit held), ``frames``, ``failed`` (the labels of the limits that did not) and
    ``results``: per limit ``channel``, ``kind``, ``label``, ``unit``, ``low``, ``high``, ``value`` (the mean), ``min``, ``max``, ``std``, ``passed``,
    ``margin`` (the worst distance to a bound, negative outside), ``fails`` (frames that missed it) and ``reason`` (why a measurement did not apply)."""
    current_host()
    lims = _limits(limits, channel)
    got = _frames(source, frames, timeout)
    run = _t.LimitTest(lims)
    for f in got:
        run.add_frame(f)
    rows = []
    for lim in (l for l in lims if l.enabled):
        s = run.series(lim)
        mean = s.mean if s.n else math.nan
        ok = (run.fails.get(lim.id, 0) == 0 if each else lim.holds(mean)) and s.n > 0
        reason = next((r.reason for r in run.last if r.limit.id == lim.id and r.reason), "")
        rows.append({"channel": lim.channel, "kind": lim.kind, "label": lim.label, "unit": lim.unit, "low": lim.low, "high": lim.high,
                     "value": s.mean if s.n else None, "min": s.min if s.n else None, "max": s.max if s.n else None, "std": s.std if s.n else None,
                     "passed": bool(ok), "margin": run.worst.get(lim.id), "fails": run.fails.get(lim.id, 0), "reason": reason})
    return {"passed": all(r["passed"] for r in rows) and bool(rows), "frames": run.frames, "failed": [r["label"] for r in rows if not r["passed"]], "results": rows}


def stats(source, kinds=None, channel: str = "CH1", frames: int = 10, timeout: Optional[float] = 10.0) -> Dict[str, Dict[str, Any]]:
    """The statistics of measurements over frames: ``source`` as for ``check`` (``frames`` of a scope are captured), ``kinds`` the measurements (default
    ``freq``, ``period``, ``pk2pk``, ``amplitude``, ``mean``, ``rms``). Returns ``{kind: {"n", "mean", "std", "min", "max", "unit"}}``; a frame in which a
    measurement does not apply (no edges) is left out of its ``n``."""
    current_host()
    ks = _kinds(kinds)
    got = _frames(source, frames, timeout)
    try:
        return _t.statistics(got, channel, ks)
    except ValueError as exc:
        raise ScriptError(str(exc)) from None


def _setter(dev: devices.Scope, setting: str, channel: str):
    """``(apply, undo)`` for a setting: ``apply(value)`` changes it, ``undo()`` puts the value it had back."""
    if setting not in SETTINGS:
        raise ScriptError(f"unknown setting {setting!r}; the settings are {', '.join(SETTINGS)}")
    now = dev.settings()
    if setting in ("timebase", "per_div", "sample_rate"):
        orig = {"timebase_s": now["timebase_s"]}
        apply = {"timebase": lambda v: dev.set(timebase_s=float(v)), "per_div": lambda v: dev.timebase(per_div=float(v)),
                 "sample_rate": lambda v: dev.timebase(sample_rate=float(v))}[setting]
    elif setting == "trigger_level":
        orig = {"trigger": {"level": now["trigger"]["level"]}}
        apply = lambda v: dev.trigger(level=float(v))                      # noqa: E731
    else:
        if channel not in now["channels"]:
            raise ScriptError(f"the scope has no channel {channel!r} (it has {', '.join(now['channels'])})")
        field = CHANNEL_FIELDS[setting]
        orig = {"channels": {channel: {field: now["channels"][channel][field]}}}
        apply = lambda v: dev.channel_settings(channel, **{field: v})     # noqa: E731
    return apply, lambda: dev.set(**orig)


def sweep(scope, setting: str, values: Sequence, kinds=None, channel: str = "CH1", frames: int = 3, settle: float = 0.3, limits=None, restore: bool = True,
          timeout: Optional[float] = 10.0) -> List[Dict[str, Any]]:
    """Step a setting of an oscilloscope through ``values`` and measure at each step. ``setting`` is ``"timebase"`` (the duration of a frame, s),
    ``"per_div"`` (s per division), ``"sample_rate"`` (Sa/s), ``"trigger_level"`` (V) or, of ``channel``, ``"range"`` (V full screen), ``"offset"``, ``"coupling"``,
    ``"probe"``, ``"bandwidth"``. After each change the script waits ``settle`` s and captures ``frames`` frames; ``kinds`` are the measurements (see ``stats``)
    and ``limits`` (see ``check``) add a verdict. The scope is run if it was stopped; with ``restore`` (default) the setting - and the run state - are put back
    when the sweep ends, however it ends. Returns a list, one dict per value: ``value``, ``frames``, ``measurements`` (``{kind: {"mean", "std", "min", "max",
    "n", "unit"}}``) and, with limits, ``passed`` and ``failed`` (the labels). The scope refuses an impossible value with a ``DeviceError`` naming the reasons."""
    current_host()
    dev = _scope(scope)
    ks = _kinds(kinds)
    lims = None if limits is None else _limits(limits, channel)
    values = list(values)
    if not values:
        raise ScriptError("there are no values to sweep")
    apply, undo = _setter(dev, setting, channel)
    was = dev.status().get("run", "stop")
    rows: List[Dict[str, Any]] = []
    try:
        if was != "run":
            dev.run()
        for v in values:
            apply(v)
            sleep(float(settle))
            got = dev.capture(int(frames), timeout)
            row: Dict[str, Any] = {"value": v, "frames": len(got), "measurements": _t.statistics(got, channel, ks)}
            if lims is not None:
                res = check(got, lims, channel)
                row.update(passed=res["passed"], failed=res["failed"])
            rows.append(row)
    finally:
        if restore:
            try:
                undo()
                if was == "stop":
                    dev.stop()
            except Exception as exc:                                       # noqa: BLE001  (putting it back must not hide what went wrong)
                note(f"could not put the {setting} of {dev.name} back: {exc}")
    return rows


def log(source, path, kinds=None, channel: str = "CH1", interval: float = 1.0, duration: Optional[float] = None, count: Optional[int] = None, limits=None,
        timeout: Optional[float] = 10.0) -> int:
    """Write a measurement to a CSV file every ``interval`` seconds - from the next frame of the oscilloscope ``source`` (a device, its name or id) - until
    ``duration`` seconds or ``count`` rows, or until the script is stopped. Columns: ``time_s`` (on the session timeline), ``epoch_s``, one per measurement of
    ``kinds`` (default ``freq``, ``period``, ``pk2pk``, ``amplitude``, ``mean``, ``rms``; empty when it does not apply) and, with ``limits`` (see ``check``), ``pass``
    (1 or 0). The file is complete up to its last row whatever happens. Returns the number of rows written."""
    host = current_host()
    dev = _scope(source)
    ks = _kinds(kinds)
    lims = None if limits is None else _limits(limits, channel)
    if not float(interval) >= 0:
        raise ScriptError("interval is a number of seconds, 0 or more")
    if duration is not None and not float(duration) >= 0:
        raise ScriptError("duration is a number of seconds, 0 or more")
    clock = host.ctx.live.clock
    start, rows = time.monotonic(), 0
    with writing(path) as out:
        with open(out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["time_s", "epoch_s"] + ks + (["pass"] if lims is not None else []))
            while True:
                f = dev.wait_frame(timeout)
                if channel not in f.channels:
                    raise ScriptError(f"the frame has no channel {channel!r} (it has {', '.join(f.channels)})")
                m = _measure.measure_frame(f, channel, ks)
                t = clock.now() / 1e9
                row = [f"{t:.6f}", f"{clock.t0_wall_ns / 1e9 + t:.3f}"] + ["" if not math.isfinite(m[k]) else f"{m[k]:.9g}" for k in ks]
                if lims is not None:
                    row.append(1 if all(r.passed for r in _t.measure_limits(f, lims)) else 0)
                w.writerow(row)
                fh.flush()
                rows += 1
                if (count is not None and rows >= int(count)) or (duration is not None and time.monotonic() - start >= float(duration)):
                    break
                sleep(float(interval))
    return rows


def _mask(spec) -> _wm.WaveformMask:
    """A mask from what a script holds: the dict ``make_mask`` returned, its JSON text, a ``WaveformMask`` or the path of a file ``save_mask`` wrote."""
    if isinstance(spec, _wm.WaveformMask):
        return spec
    try:
        if isinstance(spec, dict):
            return _wm.WaveformMask.from_dict(spec)
        if isinstance(spec, str) and spec.lstrip().startswith("{"):
            return _wm.WaveformMask.from_json(spec)
        return _wm.WaveformMask.from_json(resolve_path(spec).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ScriptError(f"cannot read the mask {spec!r}: {exc.strerror or exc}") from None
    except (ValueError, TypeError, KeyError) as exc:
        raise ScriptError(f"not a usable mask: {exc}") from None


def make_mask(reference=None, channel: str = "CH1", frames: int = 10, tolerance: float = 0.1, time_tolerance: float = 0.0, relative: float = 0.0,
              sigma: Optional[float] = None, upper=None, lower=None, keepout=(), t0: Optional[float] = None, t1: Optional[float] = None, high: Optional[float] = None,
              low: Optional[float] = None, name: Optional[str] = None, timeout: Optional[float] = 10.0) -> Dict[str, Any]:
    """A waveform mask: two limit curves over time (volts against seconds from the trigger point) and, optionally, keep-out areas the waveform must not enter -
    for ``mask_check``. Three ways to make one. From a *golden waveform*: ``reference`` is an oscilloscope (``frames`` of it are captured and averaged) or frames
    you have; the band is the mean of the frames widened by ``tolerance`` volts, by ``relative`` of its peak to peak, by ``sigma`` standard deviations of the frames
    (several frames) and in time by ``time_tolerance`` seconds (the waveform may be that early or late). From limit curves: ``upper`` and / or ``lower`` as points
    ``[(t, volts), ...]``. From a constant band: ``low`` and / or ``high`` volts between ``t0`` and ``t1`` seconds. ``keepout`` adds polygons of ``(t, volts)``
    to any of them. Returns a dict - ``name``, ``t``, ``upper``, ``lower`` (None: no limit there) and ``keepouts`` - that is JSON, can be saved with ``save_mask``
    and handed back to ``mask_check``."""
    current_host()
    try:
        if reference is not None:
            if upper or lower or low is not None or high is not None:
                raise ValueError("give a reference or limits, not both")
            m = _wm.from_reference(_frames(reference, frames, timeout), channel, float(tolerance), float(time_tolerance), float(relative), sigma, name or "reference")
            m.keepouts = [[(float(a), float(b)) for a, b in p] for p in keepout]
        elif upper or lower:
            m = _wm.from_points(upper, lower, keepout, name or "mask")
        elif low is not None or high is not None:
            if t0 is None or t1 is None:
                raise ValueError("a constant band needs t0 and t1")
            b = _wm.band(float(t0), float(t1), low, high, name or "band")
            m = _wm.from_points(list(zip(b.t, b.upper)) if high is not None else None, list(zip(b.t, b.lower)) if low is not None else None, keepout, b.name)
        elif keepout:
            m = _wm.from_points(keepouts=keepout, name=name or "mask")
        else:
            raise ValueError("give a reference, limit curves (upper / lower), a band (low / high with t0 and t1) or keep-out areas")
    except ValueError as exc:
        raise ScriptError(str(exc)) from None
    problems = m.problems()
    if problems:
        raise ScriptError("the mask cannot work: " + "; ".join(problems))
    return m.to_dict()


def mask_check(source, mask, channel: str = "CH1", frames: int = 1, timeout: Optional[float] = 10.0) -> Dict[str, Any]:
    """Whether a waveform stays inside a mask. ``source`` is an oscilloscope (the next ``frames`` frames are captured) or frames you have; ``mask`` is what
    ``make_mask`` returned, its JSON text or the path of a file ``save_mask`` wrote. Returns ``passed`` (every frame stayed inside), ``frames``, ``failed`` (how
    many did not), ``violations`` (samples outside, in all), ``worst_excess`` (V beyond a limit, the worst of all), ``min_margin`` (V, the nearest approach to a
    limit; negative when one was crossed) and ``results`` per frame: ``passed``, ``violations``, ``points``, ``ratio``, ``worst_excess``, ``worst_t``, ``first_t``
    (s from the trigger point), ``margin``, ``reason``."""
    current_host()
    m = _mask(mask)
    got = _frames(source, frames, timeout)
    run = _wm.MaskRun(m, channel)
    results = []
    for f in got:
        run.add_frame(f)
        results.append(run.last.to_dict())
    s = run.summary()
    return {"passed": bool(s["ok"]), "frames": s["frames"], "failed": s["failed"], "violations": s["violations"], "worst_excess": s["worst_excess"],
            "min_margin": s["min_margin"], "results": results}


def save_mask(mask, path) -> Any:
    """Write a mask (what ``make_mask`` returned) to a text file - the golden waveform of a production test - and return the full path (path rules as for exports)."""
    current_host()
    m = _mask(mask)
    with writing(path) as out:
        out.write_text(m.to_json(), encoding="utf-8")
    return out


def load_mask(path) -> Dict[str, Any]:
    """Read a mask a script saved with ``save_mask``; returns the dict ``mask_check`` takes."""
    current_host()
    return _mask(path).to_dict()


PLOT_POINTS = 400


def _plot_points(frame, channel: str) -> List[List[float]]:
    """The waveform of a frame as at most ``PLOT_POINTS`` points ``[t, volts]`` for a report (each stretch is drawn by its minimum and maximum)."""
    y = frame.channels[channel]
    n = len(y)
    if n <= PLOT_POINTS:
        return [[(i - frame.trigger_index) / frame.sample_rate, float(y[i])] for i in range(n)]
    edges = [int(round(k * n / (PLOT_POINTS // 2))) for k in range(PLOT_POINTS // 2 + 1)]
    pts: List[List[float]] = []
    for a, b in zip(edges[:-1], edges[1:]):
        seg = y[a:max(b, a + 1)]
        lo, hi = int(a + seg.argmin()), int(a + seg.argmax())
        for i in sorted({lo, hi}):
            pts.append([(i - frame.trigger_index) / frame.sample_rate, float(y[i])])
    return pts


def sequence(scope, steps: Sequence[Dict[str, Any]], title: str = "Scope test", report=None, stop_on_fail: bool = False, frames: int = 3, channel: str = "CH1",
             operator: str = "", notes: str = "", restore: bool = True, timeout: Optional[float] = 10.0) -> Dict[str, Any]:
    """Run a test: a list of steps, each of which can change things, wait, capture frames of an oscilloscope and check them - then a verdict and, with ``report``, a
    page for the file. A step is a dict: ``name``; ``do`` (a function, or a list of them, called first - switch a supply, select a mode; an exception fails the step
    and is written in the report); ``scope`` (``{setting: value}`` for the scope - ``"timebase"``, ``"per_div"``, ``"sample_rate"``, ``"trigger_level"``, ``"range"``,
    ``"offset"``, ``"coupling"``, ``"probe"``, ``"bandwidth"`` as for ``sweep``); ``settle`` (seconds to wait after the changes; default 0.3 when it changed anything);
    ``frames`` and ``channel`` (default those of the call); ``limits`` (as for ``check``) and / or ``mask`` (as for ``mask_check``); ``kinds`` (measurements to give
    statistics of, as for ``stats``); ``plot`` (draw the last frame in the report; default True when there is one). A step passes when it raised nothing and every
    limit and the mask held. With ``stop_on_fail`` the steps after a failed one are not run. The scope is run if it was stopped and, with ``restore``, its settings and
    run state are put back when the test ends, however it ends. ``report`` is the path of an HTML page (a ``.json`` path gets the result as JSON): the verdict, the steps
    with their limits, mask, statistics and an SVG of each waveform with its mask band - one file, nothing to install to read it. Returns ``title``, ``passed`` (every step),
    ``started`` (epoch s), ``duration`` (s), ``scope``, ``version``, ``report`` (the path written or None) and ``steps``: per step ``name``, ``passed``, ``failed`` (labels),
    ``error``, ``skipped`` (why it was not run), ``duration``, ``settings``, ``frames``, ``check`` (what ``check`` returned), ``mask`` (what ``mask_check`` returned, with
    its ``name``), ``stats``, ``plot`` and ``band``."""
    current_host()
    dev = _scope(scope)
    steps = list(steps)
    if not steps:
        raise ScriptError("there are no steps to run")
    for i, s in enumerate(steps, 1):
        if not isinstance(s, dict):
            raise ScriptError(f"step {i} is a dict (name, limits, mask, ...), not {s!r}")
        unknown = sorted(set(s) - {"name", "do", "scope", "settle", "frames", "channel", "limits", "mask", "kinds", "plot"})
        if unknown:
            raise ScriptError(f"step {i}: unknown key(s) {', '.join(unknown)}; a step has name, do, scope, settle, frames, channel, limits, mask, kinds, plot")
        for key in (s.get("scope") or {}):
            if key not in SETTINGS:
                raise ScriptError(f"step {i}: unknown scope setting {key!r}; the settings are {', '.join(SETTINGS)}")
        if s.get("limits") is not None:
            _limits(s["limits"], s.get("channel", channel))
        if s.get("mask") is not None:
            _mask(s["mask"])
        if s.get("kinds") is not None:
            _kinds(s["kinds"])
    was = dev.status().get("run", "stop")
    started, t_start = time.time(), time.monotonic()
    undo: List[Any] = []
    results: List[Dict[str, Any]] = []
    failed_earlier = False
    try:
        if was != "run":
            dev.run()
        for i, s in enumerate(steps, 1):
            name = str(s.get("name") or f"Step {i}")
            if failed_earlier and stop_on_fail:
                results.append({"name": name, "passed": None, "failed": [], "error": None, "skipped": "an earlier step failed", "duration": 0.0, "settings": {}, "frames": 0})
                reporting.case(f"{title}: {name}", None, "an earlier step failed", 0.0, str(title))
                continue
            ch = str(s.get("channel", channel))
            row: Dict[str, Any] = {"name": name, "passed": None, "failed": [], "error": None, "skipped": None, "duration": 0.0, "settings": {}, "frames": 0}
            t0 = time.monotonic()
            try:
                for key, value in (s.get("scope") or {}).items():
                    apply, back = _setter(dev, key, ch)
                    undo.append(back)
                    apply(value)
                    row["settings"][key] = value
                calls = s.get("do") or []
                for fn in ([calls] if callable(calls) else list(calls)):
                    fn()
                changed = bool(row["settings"]) or bool(calls)
                sleep(float(s.get("settle", 0.3 if changed else 0.0)))
                got = dev.capture(int(s.get("frames", frames)), timeout)
                row["frames"] = len(got)
                verdicts = []
                if s.get("limits") is not None:
                    row["check"] = check(got, s["limits"], ch)
                    verdicts.append(row["check"]["passed"])
                    row["failed"] += row["check"]["failed"]
                if s.get("mask") is not None:
                    m = _mask(s["mask"])
                    res = mask_check(got, m, ch)
                    row["mask"] = {**res, "name": m.name}
                    row["band"] = {"t": m.to_dict()["t"], "upper": m.to_dict()["upper"], "lower": m.to_dict()["lower"]} if m.t else None
                    verdicts.append(res["passed"])
                    if not res["passed"]:
                        row["failed"].append(f"waveform mask '{m.name}'")
                if s.get("kinds") is not None:
                    row["stats"] = _t.statistics(got, ch, _kinds(s["kinds"]))
                if s.get("plot", report is not None) and ch in got[-1].channels:
                    row["plot"] = _plot_points(got[-1], ch)
                row["passed"] = all(verdicts)
            except ScriptStopped:
                raise
            except Exception as exc:                                         # noqa: BLE001  (a step that raised fails, and the report says what)
                row["error"] = f"{type(exc).__name__}: {exc}"
                row["passed"] = False
            row["duration"] = time.monotonic() - t0
            results.append(row)
            reporting.case(f"{title}: {name}", row["passed"], row["error"] or "; ".join(row["failed"]), row["duration"], str(title))
            failed_earlier = failed_earlier or row["passed"] is False
    finally:
        if restore:
            for back in reversed(undo):
                try:
                    back()
                except Exception as exc:                                     # noqa: BLE001  (putting it back must not hide what went wrong)
                    note(f"could not put a setting of {dev.name} back: {exc}")
            try:
                if was == "stop":
                    dev.stop()
            except Exception:                                                # noqa: BLE001
                pass
    out: Dict[str, Any] = {"title": str(title), "passed": all(r["passed"] is True for r in results), "started": started, "duration": time.monotonic() - t_start,
                           "scope": dev.name, "operator": str(operator), "notes": str(notes), "version": __version__, "report": None, "steps": results}
    if report is not None:
        out["report"] = str(write_report(out, report))
    return out


def write_report(result: Dict[str, Any], path) -> Any:
    """Write the report of a ``sequence`` result: an HTML page, or - for a path that ends in ``.json`` - the result as JSON. Returns the full path written (path rules as
    for exports)."""
    current_host()
    with writing(path) as out:
        if str(out).lower().endswith(".json"):
            out.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
        else:
            out.write_text(_report.render(result), encoding="utf-8")
    return out
