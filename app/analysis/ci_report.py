"""What a script run leaves for a CI system: the test cases it recorded (``ampersift.report.case``), the values it measured (``report.metric``), how the run ended
and what it printed - as JUnit XML (Jenkins, GitLab, GitHub Actions, Azure DevOps read it) or as JSON. Pure: ``--run script.py --report FILE`` and
``ampersift.report.write`` both use it."""
from __future__ import annotations

import json
import socket
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Sequence

MAX_TEXT = 200_000                          # what is kept of the output: the end of it


def summary(cases: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """``tests``, ``passed``, ``failed`` and ``skipped`` (``passed`` None) of the cases."""
    passed = sum(1 for c in cases if c.get("passed") is True)
    skipped = sum(1 for c in cases if c.get("passed") is None)
    return {"tests": len(cases), "passed": passed, "failed": len(cases) - passed - skipped, "skipped": skipped}


def _tail(text: str) -> str:
    return text if len(text) <= MAX_TEXT else "...(earlier output left out)...\n" + text[-MAX_TEXT:]


def _clean(text: str) -> str:
    """XML 1.0 has no room for most control characters."""
    return "".join(ch for ch in text if ch in "\t\n\r" or ord(ch) >= 32)


def json_document(script: str, args: Sequence[str], state: str, exit_code: int, started: float, duration: float, cases: Sequence[Dict[str, Any]],
                  metrics: Sequence[Dict[str, Any]], failure: Optional[Dict[str, Any]], stdout: str, stderr: str, simulated: bool = False) -> Dict[str, Any]:
    """The run as a JSON-able dict."""
    return {"script": script, "args": list(args), "state": state, "exit_code": int(exit_code), "started": started, "finished": started + duration, "duration": duration,
            "simulated": bool(simulated), "failure": failure, "summary": summary(cases), "cases": [dict(c) for c in cases], "metrics": [dict(m) for m in metrics],
            "stdout": _tail(stdout), "stderr": _tail(stderr)}


def junit_xml(doc: Dict[str, Any]) -> str:
    """JUnit XML for the document ``json_document`` made: one ``testsuite`` named after the script with a ``testcase`` per recorded case (``failure`` for one that did
    not pass, ``skipped`` for one that was not run), the measured values as ``properties``, and - when the script itself raised, timed out or was stopped - one more
    case named ``script`` with an ``error``."""
    cases: List[Dict[str, Any]] = doc.get("cases", [])
    failure = doc.get("failure")
    run_failed = doc.get("state") not in ("finished",) or bool(failure)
    s = summary(cases)
    suite = ET.Element("testsuite", {"name": str(doc.get("script", "script")), "tests": str(s["tests"] + (1 if run_failed else 0)), "failures": str(s["failed"]),
                                      "errors": str(1 if run_failed else 0), "skipped": str(s["skipped"]), "time": f"{doc.get('duration', 0.0):.3f}",
                                      "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(doc.get("started", time.time()))), "hostname": socket.gethostname()})
    props = ET.SubElement(suite, "properties")
    for m in doc.get("metrics", []):
        ET.SubElement(props, "property", {"name": str(m.get("name", "")), "value": f"{m.get('value')}" + (f" {m['unit']}" if m.get("unit") else "")})
    for c in cases:
        tc = ET.SubElement(suite, "testcase", {"classname": str(c.get("suite") or doc.get("script", "script")), "name": str(c.get("name", "")),
                                               "time": f"{(c.get('duration') or 0.0):.3f}"})
        if c.get("passed") is False:
            ET.SubElement(tc, "failure", {"message": _clean(str(c.get("message") or "failed")), "type": "AssertionError"}).text = _clean(str(c.get("message") or "failed"))
        elif c.get("passed") is None:
            ET.SubElement(tc, "skipped", {"message": _clean(str(c.get("message") or "not run"))})
    if run_failed:
        tc = ET.SubElement(suite, "testcase", {"classname": str(doc.get("script", "script")), "name": "script", "time": f"{doc.get('duration', 0.0):.3f}"})
        kind = (failure or {}).get("kind") or {"stopped": "Stopped"}.get(str(doc.get("state")), "RunError")
        msg = (failure or {}).get("message") or f"the script ended as {doc.get('state')} (exit code {doc.get('exit_code')})"
        ET.SubElement(tc, "error", {"message": _clean(str(msg)), "type": str(kind)}).text = _clean(str((failure or {}).get("text") or msg))
    ET.SubElement(suite, "system-out").text = _clean(str(doc.get("stdout", "")))
    ET.SubElement(suite, "system-err").text = _clean(str(doc.get("stderr", "")))
    root = ET.Element("testsuites", {"tests": suite.get("tests"), "failures": suite.get("failures"), "errors": suite.get("errors"), "time": suite.get("time")})
    root.append(suite)
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def render(doc: Dict[str, Any], path: str) -> str:
    """The report for ``path``: JUnit XML for a ``.xml`` file name, JSON otherwise."""
    if str(path).lower().endswith(".xml"):
        return junit_xml(doc)
    return json.dumps(doc, indent=2, default=str)
