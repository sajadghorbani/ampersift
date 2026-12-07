"""Launch the full main window offscreen with simulated devices and save a screenshot.

    python tools/shot_main.py [seconds] [preset] [output.png]
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_harness import get_app, grab, pump  # noqa: E402

from app.config.settings import Settings  # noqa: E402
from app.ui.context import AppContext  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


def main() -> None:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 6.0
    preset = sys.argv[2] if len(sys.argv) > 2 else ""
    out = sys.argv[3] if len(sys.argv) > 3 else str(Path(tempfile.gettempdir()) / "ippk_main.png")
    app = get_app()
    tmp = Path(tempfile.mkdtemp(prefix="ippk_shot_"))
    settings = Settings(tmp / "settings.json")
    settings.prefs["recordings_dir"] = str(tmp / "rec")
    ctx = AppContext(settings)
    win = MainWindow(ctx, restore_workspace=False)
    win.resize(1536, 1024)
    if preset:
        win.tabs.new_tab(preset=preset)
    win.show()
    ctx.set_live_window(12.0)
    win.add_demo_sources()
    pump(app, seconds)
    # a selection so the read-outs have something to show
    chart = next((p for p in win.tabs.current_tab().panels() if p.panel_type == "power_chart"), None)
    if chart is not None:
        a, b = chart.vb.viewRange()[0]
        chart.set_window(a + (b - a) * 0.55, a + (b - a) * 0.85)
        chart.add_marker_at(a + (b - a) * 0.6, "Wakeup")
        chart.add_marker_at(a + (b - a) * 0.8, "Sleep")
        pump(app, 2.5)
    grab(win, out)
    print("saved", out)
    win.close()


if __name__ == "__main__":
    main()
