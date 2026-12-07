"""Test results for CI: a script records cases and measured values, and ``python -m app --run script.py --report result.xml`` hands them to a CI system.

``report.case(name, passed)`` records a test case (``passed`` None: skipped), ``report.metric(name, value, unit)`` a measured value; ``scopetest.sequence`` records
every step as a case by itself. The record belongs to the run of the script (the Scripts tab, ``--run`` or a script sent through the control API). With ``--report`` the
file is written when the script ends, as JUnit XML (``.xml``: Jenkins, GitLab, GitHub Actions, Azure DevOps read it) or JSON, and the exit code is 3 when the script
finished but a case did not pass. ``report.write`` writes the same file from inside the script.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from ..analysis import ci_report as _ci
from .paths import writing
from .runtime import ScriptError, current_host, current_run


def _store(kind: str) -> List[Dict[str, Any]]:
    """The list of ``kind`` (``cases`` / ``metrics``) of the calling script's run - or, outside a script, of the host."""
    host = current_host()
    run = current_run()
    if run is not None:
        return getattr(run, kind)
    return host.__dict__.setdefault(f"_report_{kind}", [])


def case(name: str, passed: Optional[bool], message: str = "", duration: Optional[float] = None, suite: str = "") -> Dict[str, Any]:
    """Record a test case: ``passed`` True, False, or None for one that was not run. ``message`` says why it failed (it goes in the report), ``duration`` is its time in
    seconds and ``suite`` groups cases (the ``classname`` of JUnit). Returns what was recorded. A script that records a failed case exits with code 3 under ``--run``."""
    if not str(name).strip():
        raise ScriptError("a test case needs a name")
    entry = {"name": str(name), "passed": None if passed is None else bool(passed), "message": str(message), "duration": None if duration is None else float(duration),
             "suite": str(suite), "t": time.time()}
    _store("cases").append(entry)
    return dict(entry)


def metric(name: str, value: float, unit: str = "") -> Dict[str, Any]:
    """Record a measured value for the report (``report.metric("idle current", 3.2e-6, "A")``): kept in the JSON, listed as a property in JUnit. Returns what was recorded."""
    if not str(name).strip():
        raise ScriptError("a metric needs a name")
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ScriptError(f"a metric is a number, not {value!r}") from None
    entry = {"name": str(name), "value": v, "unit": str(unit), "t": time.time()}
    _store("metrics").append(entry)
    return dict(entry)


def cases() -> List[Dict[str, Any]]:
    """The test cases this script recorded so far (``name``, ``passed``, ``message``, ``duration``, ``suite``, ``t``), oldest first."""
    return [dict(c) for c in _store("cases")]


def metrics() -> List[Dict[str, Any]]:
    """The values this script recorded so far (``name``, ``value``, ``unit``, ``t``), oldest first."""
    return [dict(m) for m in _store("metrics")]


def summary() -> Dict[str, int]:
    """``tests``, ``passed``, ``failed`` and ``skipped`` of the cases recorded so far."""
    return _ci.summary(_store("cases"))


def clear() -> None:
    """Forget the cases and values recorded so far."""
    _store("cases").clear()
    _store("metrics").clear()


def write(path, title: Optional[str] = None) -> Any:
    """Write what was recorded so far to a file - JUnit XML for a ``.xml`` path, JSON otherwise - and return the full path (path rules as for exports). The file is the
    one ``--report`` writes at the end of the run, for the cases of the moment (``title`` names the suite, default the script)."""
    run = current_run()
    now = time.time()
    started = now - (run.elapsed_s if run is not None else 0.0)
    script = title or (run.filename if run is not None and run.filename and not run.filename.startswith("<") else "script")
    doc = _ci.json_document(script, [], "finished", 0, started, now - started, _store("cases"), _store("metrics"), None, run.stdout_text if run else "",
                            run.stderr_text if run else "")
    with writing(path) as out:
        out.write_text(_ci.render(doc, str(out)), encoding="utf-8")
    return out
