"""tools/hw_features.py - the read-only check of the newer features on real instruments - proved here only against simulated sources: that the script itself runs, reports
PASS / FAIL / NOT RUN, writes its files, and exits with the codes it documents. It says nothing about real instruments."""
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "hw_features.py"


def run(*argv, timeout=300, env=None):
    e = dict(os.environ, PYTHONIOENCODING="utf-8")
    e.pop("IPPK_CONFIG_DIR", None)
    e.update(env or {})
    return subprocess.run([sys.executable, str(TOOL), *argv], cwd=str(ROOT), env=e, capture_output=True, text=True, timeout=timeout)


def test_the_simulated_run_passes_every_section_writes_its_files_and_the_junit_report(tmp_path):
    out = tmp_path / "out"
    p = run("--simulate", "--publish", "--record", "--seconds", "5", "--out", str(out), "--report", str(tmp_path / "r.xml"))
    assert p.returncode == 0, p.stdout + p.stderr
    text = p.stdout
    for line in ("Power analysis on Sim PPK A", "Scope tests on Sim Scope", "Publishing", "Rolling recording"):
        assert line in text
    assert "FAIL" not in text.replace("FAILED", "") and text.count("[ PASS  ]") >= 18
    assert "[NOT RUN] decode capture rules" in text and "[NOT RUN] MQTT publisher" in text
    assert "power.states finds at least one state" in text and "scopetest.sequence passes both steps" in text and "it finished cleanly" in text
    html = (out / "scope_sequence.html").read_text(encoding="utf-8")
    assert "hw_features" in html and "<svg" in html
    recordings = [d for d in (out / "recordings").iterdir() if d.is_dir()]
    assert len(recordings) == 1 and recordings[0].name.endswith("_hwcheck") and json.loads((recordings[0] / "manifest.json").read_text(encoding="utf-8"))["status"] == "complete"
    suite = ET.fromstring((tmp_path / "r.xml").read_text(encoding="utf-8")).find("testsuite")
    assert int(suite.get("tests")) >= 20 and suite.get("failures") == "0" and suite.get("skipped") == "2"


def test_a_check_that_fails_is_a_fail_line_and_exit_code_3(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    p = run("--ppk", "No such source", "--config-dir", str(cfg), "--seconds", "3", "--out", str(tmp_path / "out"))
    assert p.returncode == 3, p.stdout + p.stderr
    assert "[ FAIL  ]" in p.stdout and "No such source" in p.stdout
    assert "1 failed" in p.stdout


def test_the_list_shows_the_saved_sources_and_opens_nothing(tmp_path):
    sys.path.insert(0, str(ROOT))
    from app.config.settings import Settings
    from app.devices.specs import KIND_PPK2, SourceSpec
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    s = Settings(cfg / "settings.json")
    spec = SourceSpec.new(KIND_PPK2, "Bench PPK", simulated=True)
    spec.auto_connect = True
    s.set_sources([spec])
    s.save()
    p = run("--list", "--config-dir", str(cfg))
    assert p.returncode == 0, p.stderr
    assert "1 saved source(s)" in p.stdout and "Bench PPK" in p.stdout and "ppk2" in p.stdout and "connects at start" in p.stdout


@pytest.mark.parametrize("argv,why", [((), "name something to check"), (("--mqtt-broker", "x", "--ppk", "A"), "belongs to --publish"), (("--ppk", "A", "--seconds", "1"), "at least 3"),
                                        (("--publish", "--mqtt-password-file", "/no/such/file"), "cannot read")])
def test_wrong_options_end_with_exit_code_2(argv, why):
    p = run(*argv)
    assert p.returncode == 2 and why in p.stderr, p.stderr
