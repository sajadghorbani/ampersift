"""Offscreen UI harness: build a context with simulated devices, drive panels, grab screenshots.

Used by the UI tests and by developers (``python tools/ui_harness.py``) to verify rendering
without a display.  Not part of the application.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if sys.platform == "win32":
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PyQt6 import QtWidgets  # noqa: E402

from app.config.settings import Settings  # noqa: E402
from app.devices.specs import KIND_PPK2, KIND_UART, SimParams, SourceSpec  # noqa: E402
from app.ui.context import AppContext  # noqa: E402
from app.ui.theme import apply_theme  # noqa: E402


_APP = None


def get_app():
    """The application object, kept alive for the whole process so that widgets freed late never outlive it."""
    global _APP
    _APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    apply_theme(_APP)
    return _APP


def make_ctx(tmpdir=None, n_ppk=2, n_uart=2, connect=True, **sim_overrides) -> AppContext:
    tmpdir = Path(tmpdir or tempfile.mkdtemp(prefix="ippk_ui_"))
    settings = Settings(tmpdir / "settings.json")
    settings.prefs["recordings_dir"] = str(tmpdir / "rec")
    ctx = AppContext(settings)
    palette = ["#4aa3ff", "#ff8a3d", "#5ad17a", "#e06cff"]
    for i in range(n_ppk):
        s = SourceSpec.new(KIND_PPK2, f"PPK {chr(65 + i)}", color=palette[i], simulated=True)
        s.sim = SimParams(seed=i + 1, sleep_ua=3.2 * (1 + 8 * i), period_s=1.0 + 0.4 * i, active_ma=6.5 + 2 * i,
                          phase_s=0.4, **sim_overrides).to_dict()
        ctx.manager.add(s)
    for i in range(n_uart):
        s = SourceSpec.new(KIND_UART, f"UART {chr(65 + i)}", color=palette[(i + 1) % 4], simulated=True)
        s.sim = SimParams(seed=i + 1, sleep_ua=3.2 * (1 + 8 * i), period_s=1.0 + 0.4 * i, active_ma=6.5 + 2 * i,
                          phase_s=0.4).to_dict()
        ctx.manager.add(s)
    if connect:
        ctx.manager.connect_all()
    return ctx


def pump(app, seconds: float, widgets=(), hz: int = 30) -> None:
    """Run the event loop while refreshing widgets, like the main window's timer does."""
    end = time.time() + seconds
    while time.time() < end:
        for w in widgets:
            (getattr(w, "refresh", None) or w.tick)()
        app.processEvents()
        time.sleep(1.0 / hz)


def grab(widget, path) -> None:
    widget.grab().save(str(path))


if __name__ == "__main__":
    from app.ui.panels.power_chart import PowerChartPanel
    from app.ui.panels.uart_log import UartLogPanel

    app = get_app()
    ctx = make_ctx()
    chart, log = PowerChartPanel(ctx), UartLogPanel(ctx)
    chart.set_sync_group("A")
    log.set_sync_group("A")
    host = QtWidgets.QWidget()
    lay = QtWidgets.QHBoxLayout(host)
    lay.addWidget(chart, 3)
    lay.addWidget(log, 2)
    host.resize(1400, 520)
    host.show()
    pump(app, 5.0, [chart, log])
    out = Path(tempfile.gettempdir()) / "ippk_smoke.png"
    grab(host, out)
    print("screenshot:", out)
    ctx.shutdown()
