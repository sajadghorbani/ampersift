"""Test results for CI: the cases a script records (ampersift.report), JUnit XML and JSON of a run (app/analysis/ci_report.py) and ``--run script.py --report FILE`` in a
real subprocess with its exit codes. Simulated devices only."""
import json
import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from app.analysis import ci_report as C

ROOT = Path(__file__).resolve().parent.parent


def doc_of(cases, **kw):
    base = dict(script="check.py", args=["a"], state="finished", exit_code=0, started=1_700_000_000.0, duration=2.5, cases=cases, metrics=[], failure=None, stdout="", stderr="")
    base.update(kw)
    return C.json_document(base.pop("script"), base.pop("args"), base.pop("state"), base.pop("exit_code"), base.pop("started"), base.pop("duration"), base.pop("cases"),
                           base.pop("metrics"), base.pop("failure"), base.pop("stdout"), base.pop("stderr"), **base)


# ===================================================================================================== the documents
def test_cases_are_counted_and_the_json_has_everything_a_ci_job_needs():
    cases = [{"name": "a", "passed": True}, {"name": "b", "passed": False, "message": "no"}, {"name": "c", "passed": None}, {"name": "d", "passed": True}]
    assert C.summary(cases) == {"tests": 4, "passed": 2, "failed": 1, "skipped": 1} and C.summary([]) == {"tests": 0, "passed": 0, "failed": 0, "skipped": 0}
    d = doc_of(cases, metrics=[{"name": "idle", "value": 3.2e-6, "unit": "A"}], stdout="hello\n", stderr="warn\n", simulated=True)
    assert d["script"] == "check.py" and d["args"] == ["a"] and d["state"] == "finished" and d["exit_code"] == 0 and d["finished"] == d["started"] + 2.5 and d["simulated"] is True
    assert d["summary"]["failed"] == 1 and len(d["cases"]) == 4 and d["metrics"][0]["unit"] == "A" and d["stdout"] == "hello\n" and d["failure"] is None
    assert json.loads(C.render(d, "out.json"))["cases"][1]["message"] == "no"
    big = doc_of([], stdout="x" * (C.MAX_TEXT + 100))
    assert big["stdout"].startswith("...(earlier output left out)...") and len(big["stdout"]) < C.MAX_TEXT + 100


def test_junit_xml_has_a_testcase_per_case_with_failures_skips_properties_and_the_output():
    cases = [{"name": "rail ok", "passed": True, "duration": 1.5, "suite": "board"}, {"name": "rail <bad> & more", "passed": False, "message": "pk2pk 2.1 V < 3.0 V", "duration": 0.25},
             {"name": "later", "passed": None, "message": "an earlier step failed"}]
    xml = C.junit_xml(doc_of(cases, metrics=[{"name": "idle current", "value": 3.2e-6, "unit": "A"}, {"name": "n", "value": 5, "unit": ""}], stdout="out \x07 text\n", stderr="err\n"))
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    root = ET.fromstring(xml)
    suite = root.find("testsuite")
    assert root.tag == "testsuites" and suite.get("name") == "check.py" and suite.get("tests") == "3" and suite.get("failures") == "1" and suite.get("errors") == "0" and suite.get("skipped") == "1"
    assert suite.get("time") == "2.500" and suite.get("timestamp").startswith("2023-11-1") and suite.get("hostname")
    tcs = suite.findall("testcase")
    assert [t.get("name") for t in tcs] == ["rail ok", "rail <bad> & more", "later"] and tcs[0].get("classname") == "board" and tcs[1].get("classname") == "check.py" and tcs[0].get("time") == "1.500"
    assert tcs[0].find("failure") is None and tcs[1].find("failure").get("message") == "pk2pk 2.1 V < 3.0 V" and tcs[1].find("failure").text == "pk2pk 2.1 V < 3.0 V"
    assert tcs[2].find("skipped").get("message") == "an earlier step failed"
    assert {p.get("name"): p.get("value") for p in suite.find("properties")} == {"idle current": "3.2e-06 A", "n": "5"}
    assert suite.find("system-out").text == "out  text\n" and suite.find("system-err").text == "err\n"                      # (the control character is dropped: XML 1.0 has no room for it)


def test_a_script_that_failed_timed_out_or_was_stopped_is_one_more_errored_case():
    failure = {"kind": "ZeroDivisionError", "message": "division by zero", "line": 3, "text": "Traceback...\nZeroDivisionError: division by zero\n"}
    root = ET.fromstring(C.junit_xml(doc_of([{"name": "a", "passed": True}], state="error", exit_code=1, failure=failure)))
    suite = root.find("testsuite")
    assert suite.get("tests") == "2" and suite.get("errors") == "1" and root.get("errors") == "1"
    err = suite.findall("testcase")[-1]
    assert err.get("name") == "script" and err.find("error").get("type") == "ZeroDivisionError" and err.find("error").get("message") == "division by zero" and "Traceback" in err.find("error").text
    for state, code in (("timeout", 124), ("interrupted", 130)):
        e = ET.fromstring(C.junit_xml(doc_of([], state=state, exit_code=code))).find("testsuite").find("testcase").find("error")
        assert state in e.get("message") and str(code) in e.get("message")
    clean = ET.fromstring(C.junit_xml(doc_of([])))
    assert clean.find("testsuite").get("tests") == "0" and clean.find("testsuite").get("errors") == "0" and clean.find("testsuite").find("testcase") is None
    assert C.render(doc_of([]), "R.XML").startswith("<?xml") and C.render(doc_of([]), "r.txt").lstrip().startswith("{")


# ===================================================================================================== recording from a script
@pytest.fixture
def rig(tmp_path):
    pytest.importorskip("PyQt6")
    from ui_harness import get_app, make_ctx
    from app.scripting import install_module, runtime
    from app.scripting.host import QtHost
    ap = install_module()
    get_app()
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    host = QtHost(ctx)
    runtime.bind_host(host)
    yield ap, ctx, host
    runtime.bind_host(None)
    runtime.stop_all(3.0)
    host.close()
    ctx.shutdown()


def test_cases_and_values_are_recorded_listed_summed_cleared_and_written(rig, tmp_path):
    ap, ctx, host = rig
    a = ap.report.case("first", True, duration=0.5, suite="s")
    ap.report.case("second", False, "too slow")
    ap.report.case("third", None)
    m = ap.report.metric("idle", 3.2e-6, "A")
    assert a["name"] == "first" and a["passed"] is True and a["duration"] == 0.5 and a["suite"] == "s" and m["value"] == 3.2e-6 and m["unit"] == "A" and a["t"] > 1.6e9
    assert [c["name"] for c in ap.report.cases()] == ["first", "second", "third"] and ap.report.cases()[1]["message"] == "too slow" and ap.report.cases()[2]["passed"] is None
    assert ap.report.summary() == {"tests": 3, "passed": 1, "failed": 1, "skipped": 1} and ap.report.metrics()[0]["name"] == "idle"
    ap.report.cases()[0]["name"] = "changed"
    assert ap.report.cases()[0]["name"] == "first"                                                         # (copies: the record is not edited from outside)
    xml = ap.report.write(tmp_path / "out" / "r.xml")
    assert xml == tmp_path / "out" / "r.xml" and ET.fromstring(xml.read_text(encoding="utf-8")).find("testsuite").get("failures") == "1"
    js = json.loads(ap.report.write(tmp_path / "r.json", title="mine").read_text(encoding="utf-8"))
    assert js["script"] == "mine" and js["summary"]["tests"] == 3 and js["metrics"][0]["value"] == 3.2e-6
    ap.report.clear()
    assert ap.report.cases() == [] and ap.report.metrics() == [] and ap.report.summary()["tests"] == 0
    for fn, args, msg in ((ap.report.case, (" ", True), "needs a name"), (ap.report.metric, ("", 1), "needs a name"), (ap.report.metric, ("x", "many"), "a metric is a number")):
        with pytest.raises(ap.ScriptError, match=msg):
            fn(*args)


def test_every_run_has_its_own_record_and_the_steps_of_a_test_sequence_are_cases(rig):
    from app.scripting import runtime
    ap, ctx, host = rig
    ap.report.case("outside", True)
    run = runtime.ScriptRun(host, "import ampersift as ap\nap.report.case('inside', False, 'bad')\nprint(len(ap.report.cases()))\n").start()
    run.join(20)
    assert run.state == runtime.FINISHED and run.stdout_text.strip() == "1" and [c["name"] for c in run.cases] == ["inside"] and run.cases[0]["passed"] is False
    assert [c["name"] for c in ap.report.cases()] == ["outside"]                                              # (the script's cases are not mixed with the host's)
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.stop()
    ap.report.clear()
    r = ap.scopetest.sequence(scope, [{"name": "freq", "limits": {"freq": (990, 1010)}, "frames": 1}, {"name": "wrong", "limits": {"freq": (1, 2)}, "frames": 1},
                                      {"name": "later", "limits": {"freq": (990, 1010)}}], title="Unit", stop_on_fail=True)
    got = ap.report.cases()
    assert [c["name"] for c in got] == ["Unit: freq", "Unit: wrong", "Unit: later"] and [c["passed"] for c in got] == [True, False, None] and r["passed"] is False
    assert got[1]["message"] == "CH1 Frequency" and got[2]["message"] == "an earlier step failed" and got[0]["suite"] == "Unit" and got[0]["duration"] > 0


# ===================================================================================================== --run --report
def run_app(tmp_path, script_text, *opts, timeout=180):
    script = tmp_path / "check.py"
    script.write_text(textwrap.dedent(script_text), encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), "--simulate", *opts, "--run", str(script)], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=timeout)


def test_a_passing_run_writes_junit_xml_and_exits_0(tmp_path):
    report = tmp_path / "out" / "result.xml"
    p = run_app(tmp_path, """
        import ampersift as ap
        ap.report.case("devices exist", len(ap.devices()) == 4, "expected the four demo sources")
        ap.report.metric("devices", len(ap.devices()))
        print("checked")
    """, "--report", str(report))
    assert p.returncode == 0 and "checked" in p.stdout, p.stderr
    suite = ET.fromstring(report.read_text(encoding="utf-8")).find("testsuite")
    assert suite.get("tests") == "1" and suite.get("failures") == "0" and suite.get("errors") == "0" and suite.find("testcase").get("name") == "devices exist"
    assert suite.find("system-out").text == "checked\n" and suite.find("properties").find("property").get("value") == "4.0" and suite.get("name").endswith("check.py")


def test_a_failed_case_makes_exit_code_3_and_the_json_says_what_and_why(tmp_path):
    report = tmp_path / "result.json"
    p = run_app(tmp_path, """
        import ampersift as ap
        ap.report.case("fine", True)
        ap.report.case("broken", False, "the supply sags to 2.1 V")
        print("went on")
    """, "--report", str(report))
    assert p.returncode == 3 and "1 test case did not pass" in p.stderr and "went on" in p.stdout
    doc = json.loads(report.read_text(encoding="utf-8"))
    assert doc["exit_code"] == 3 and doc["state"] == "finished" and doc["summary"] == {"tests": 2, "passed": 1, "failed": 1, "skipped": 0} and doc["simulated"] is True
    assert doc["cases"][1]["message"] == "the supply sags to 2.1 V" and doc["failure"] is None and doc["script"].endswith("check.py") and doc["duration"] > 0 and doc["stdout"] == "went on\n"


def test_a_script_that_raises_or_times_out_still_leaves_a_report_with_the_cases_so_far(tmp_path):
    report = tmp_path / "boom.xml"
    p = run_app(tmp_path, """
        import ampersift as ap
        ap.report.case("before", True)
        raise RuntimeError("it went wrong")
    """, "--report", str(report))
    assert p.returncode == 1 and "it went wrong" in p.stderr
    suite = ET.fromstring(report.read_text(encoding="utf-8")).find("testsuite")
    assert suite.get("tests") == "2" and suite.get("errors") == "1" and suite.findall("testcase")[0].get("name") == "before"
    err = suite.findall("testcase")[-1].find("error")
    assert err.get("type") == "RuntimeError" and err.get("message") == "it went wrong" and "RuntimeError" in err.text
    slow = tmp_path / "slow.json"
    p = run_app(tmp_path, """
        import ampersift as ap
        ap.report.case("started", True)
        ap.sleep(60)
    """, "--timeout", "2", "--report", str(slow))
    assert p.returncode == 124
    doc = json.loads(slow.read_text(encoding="utf-8"))
    assert doc["state"] == "timeout" and doc["exit_code"] == 124 and doc["cases"][0]["name"] == "started"


def test_a_sequence_in_a_headless_run_reports_its_steps_and_fails_the_run(tmp_path):
    report = tmp_path / "seq.xml"
    p = run_app(tmp_path, """
        import ampersift as ap
        scope = ap.add_device("scope", simulated=True, connect=True)
        r = ap.scopetest.sequence(scope, [{"name": "freq", "limits": {"freq": (990, 1010)}, "frames": 1}, {"name": "wrong", "limits": {"freq": (1, 2)}, "frames": 1}],
                                  title="Bench", report="bench.html")
        print(r["passed"], r["report"] is not None)
    """, "--report", str(report))
    assert p.returncode == 3 and "False True" in p.stdout, p.stderr
    suite = ET.fromstring(report.read_text(encoding="utf-8")).find("testsuite")
    assert [t.get("name") for t in suite.findall("testcase")] == ["Bench: freq", "Bench: wrong"] and suite.get("failures") == "1"
    assert suite.findall("testcase")[1].find("failure").get("message") == "CH1 Frequency"


def test_a_report_that_cannot_be_written_and_report_without_run_are_told(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    p = run_app(tmp_path, "print('ok')\n", "--report", str(blocker / "sub" / "r.xml"))
    assert p.returncode == 2 and "cannot write the report" in p.stderr and "ok" in p.stdout
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for argv, text in ((("--report", "r.xml"), "--report belongs to --run"), (("--serve", "--report", "r.xml"), "--serve has no window and no script: it cannot be combined with --report")):
        q = subprocess.run([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), *argv], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
        assert q.returncode == 2 and text in q.stderr, (argv, q.stderr)
