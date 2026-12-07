"""Subprocess driver for tests/test_app_launch.py: run app.main.run() headlessly for N seconds.

Usage: python _launch_driver.py <config_dir> <seconds> [app args...]
Prints one JSON line describing the main window state just before closing it.
"""
import json
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if sys.platform == "win32":
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6 import QtWidgets  # noqa: E402

cfg, seconds, extra = sys.argv[1], float(sys.argv[2]), sys.argv[3:]
summary = {}


def fake_exec(self):
    end = time.time() + seconds
    while time.time() < end:
        self.processEvents()
        time.sleep(0.01)
    from app.ui.main_window import MainWindow
    win = next(w for w in self.topLevelWidgets() if isinstance(w, MainWindow))
    ctx = win.ctx
    snap = ctx.manager.snapshot()
    summary.update(
        sources=len(ctx.manager.specs),
        states=sorted(h.state.value for h in snap.values()),
        tabs=[(win.tabs.tabText(i), sorted(p.panel_type for p in t.panels())) for i, t in enumerate(win.tabs.tabs())],
        samples=sum(h.samples_total for h in snap.values()),
        errors=[e.message for e in ctx.live.errors.snapshot() if e.level == "error"],
    )
    win.close()
    return 0


QtWidgets.QApplication.exec = fake_exec
from app.main import run  # noqa: E402

rc = run(["--config-dir", cfg] + extra)
print("SUMMARY " + json.dumps(summary))
sys.exit(rc)
