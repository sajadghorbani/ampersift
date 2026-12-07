"""Screenshots of the card features: annotations + hover sync + minimized tray, the per-device tab and a maximized card.

    python tools/shot_cards.py [output_dir]
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_harness import get_app, grab, pump  # noqa: E402

from PyQt6 import QtCore  # noqa: E402

from app.config.settings import Settings  # noqa: E402
from app.ui.context import AppContext  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir())
    out.mkdir(parents=True, exist_ok=True)
    app = get_app()
    tmp = Path(tempfile.mkdtemp(prefix="ippk_cards_"))
    settings = Settings(tmp / "settings.json")
    settings.prefs["recordings_dir"] = str(tmp / "rec")
    ctx = AppContext(settings)
    win = MainWindow(ctx, restore_workspace=False)
    win.resize(1536, 1024)
    win.show()
    ctx.set_live_window(12.0)
    win.add_demo_sources()
    pump(app, 9.0)
    tab = win.tabs.current_tab()
    panels = {p.panel_type: p for p in tab.panels()}
    chart = [p for p in tab.panels() if p.panel_type == "power_chart"][0]
    sid = ctx.live.stream_ids()[0]
    r0, r1 = ctx.stream(("live", sid)).time_range()
    a, b = ctx.display_s("live", r0), ctx.display_s("live", r1)
    w = b - a
    chart.set_window(a + w * 0.55, a + w * 0.85)
    chart.annotations.add_programmatic("text", a + w * 0.62, 6000.0, text="Radio TX burst", color="#ffd23f")
    chart.annotations.add_programmatic("arrow", a + w * 0.45, 9000.0, a + w * 0.52, 2500.0, text="wake-up", color="#ff5d73")
    chart.annotations.add_programmatic("ruler", a + w * 0.70, 800.0, a + w * 0.78, 4200.0, color="#22d3ee")
    tab.minimize_panel(panels["markers"])
    pump(app, 1.5)
    chart._mouse_moved(chart.vb.mapViewToScene(QtCore.QPointF(a + w * 0.7, 0.0)))     # hover: cursor on every synced card
    app.processEvents()
    grab(win, str(out / "cards_dashboard.png"))
    chart.copy_image()
    chart.glw.window()
    img = app.clipboard().image()
    img.save(str(out / "cards_chart_clipboard.png"))
    chart._mouse_left()
    tab.minimize_panel(panels["markers"])

    tab.maximize_panel(chart)
    pump(app, 1.2)
    grab(win, str(out / "cards_maximized.png"))
    tab.restore_layout()

    win.tabs.new_tab(preset="devices")
    pump(app, 4.0)
    grab(win, str(out / "cards_devices.png"))
    print("saved to", out)
    win.close()


if __name__ == "__main__":
    main()
