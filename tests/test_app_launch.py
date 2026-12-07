"""The real entry point, headless: start, persist, restart, restore."""
import json
import subprocess
import sys
from pathlib import Path

DRIVER = Path(__file__).parent / "_launch_driver.py"


def launch(cfg, seconds, *args):
    p = subprocess.run([sys.executable, str(DRIVER), str(cfg), str(seconds), *args], capture_output=True, text=True,
                       timeout=120)
    line = [l for l in p.stdout.splitlines() if l.startswith("SUMMARY ")]
    assert line, f"driver failed (rc={p.returncode})\nSTDOUT:{p.stdout}\nSTDERR:{p.stderr[-2000:]}"
    return json.loads(line[0][8:]), p


def test_simulate_launch_then_restart_restores_sources_and_layout(tmp_path):
    cfg = tmp_path / "cfg"
    s1, p1 = launch(cfg, 4.0, "--simulate")
    assert s1["sources"] == 4 and s1["states"] == ["running"] * 4          # 2 simulated PPK2 + 2 UART, all connected
    assert s1["samples"] > 500_000                                          # data really flowed in the real app
    assert s1["errors"] == []
    assert [t[0] for t in s1["tabs"]] == ["Main Analysis", "Battery Test", "Wakeup Analysis"]        # the reference tabs
    assert s1["tabs"][0][1] == ["devicectl", "histogram", "logic", "markers", "power_chart", "power_chart",
                                "stats", "timesel", "uart_log"]
    assert "Traceback" not in p1.stderr
    saved = json.loads((cfg / "settings.json").read_text())
    assert len(saved["sources"]) == 4 and saved["workspace"]["tabs"]

    s2, p2 = launch(cfg, 1.5)                                               # restart with no flags
    assert s2["sources"] == 4 and s2["states"] == ["idle"] * 4              # configured but not auto-connected
    assert s2["tabs"] == s1["tabs"]                                         # layout restored
    assert "Traceback" not in p2.stderr


def test_no_restore_flag_ignores_saved_layout_and_corrupt_settings_do_not_crash(tmp_path):
    cfg = tmp_path / "cfg"
    launch(cfg, 1.5, "--simulate")
    s, _ = launch(cfg, 1.0, "--no-restore")
    assert s["tabs"][0][0] == "Main Analysis"
    (cfg / "settings.json").write_text("{ broken")
    s, p = launch(cfg, 1.0)
    assert s["sources"] == 0 and "Traceback" not in p.stderr
    assert list(cfg.glob("settings.corrupt-*.json"))
