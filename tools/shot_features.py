"""Screenshot tour of chart features (offscreen). Output: PNGs in the given directory."""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_harness import get_app, grab, pump  # noqa: E402

from app.analysis.rules import PatternRule  # noqa: E402
from app.config.settings import Settings  # noqa: E402
from app.ui.context import AppContext  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


def main(outdir: str) -> None:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    app = get_app()
    tmp = Path(tempfile.mkdtemp(prefix="ippk_tour_"))
    settings = Settings(tmp / "settings.json")
    settings.prefs["recordings_dir"] = str(tmp / "rec")
    ctx = AppContext(settings)
    ctx.set_rules([PatternRule("wake", r"wake #\d+", regex=True, color="#ffd23f"),
                   PatternRule("radio", "TX start", color="#e06cff")])
    win = MainWindow(ctx, restore_workspace=False)
    win.resize(1500, 900)
    win.tabs.current_tab().apply_preset("analysis")
    win.show()
    win.add_demo_sources()
    pump(app, 7.0)
    tab = win.tabs.current_tab()
    chart = next(p for p in tab.panels() if p.panel_type == "power_chart")
    ana = next(p for p in tab.panels() if p.panel_type == "analysis")

    # 1. window selection + statistics + marker + log scale
    chart.act_log.setChecked(True)
    chart._user_range(1.0, 6.0)
    chart.set_window(2.3, 3.3)
    chart.add_marker_at(3.5, "check")
    chart.set_selected_time(4.4, emit=True, popup=True)
    pump(app, 0.6)
    for _ in range(10):
        ana.refresh()
        app.processEvents()
        ana._tick = 7
    grab(win, out / "1_selection_log_axis.png")

    # 2. logic lanes + linear axis
    chart.act_log.setChecked(False)
    chart.act_logic.setChecked(True)
    chart._user_range(1.2, 1.75)
    pump(app, 0.6)
    grab(win, out / "2_logic_lanes_zoom.png")

    # 3. peaks tab
    ana.tabs.setCurrentIndex(1)
    chart._user_range(0.0, 7.0)
    chart.set_window(0.0, 7.0)
    pump(app, 0.3)
    ana._tick = 7
    ana.refresh()
    ana.peak_thr.setValue(1500.0)
    ana._run_peaks()
    t_end = time.time() + 5
    while ana.peak_table.rowCount() == 0 and time.time() < t_end:
        pump(app, 0.05)
    pump(app, 0.5)
    grab(win, out / "3_peaks.png")

    # 4. sleep/active
    ana.tabs.setCurrentIndex(2)
    ana._run_activity()
    t_end = time.time() + 5
    while ana.act_table.rowCount() == 0 and time.time() < t_end:
        pump(app, 0.05)
    pump(app, 0.3)
    grab(win, out / "4_sleep_active.png")

    # 5. per-device preset
    tab.apply_preset("per_device")
    pump(app, 1.5)
    grab(win, out / "5_per_device.png")
    print("saved to", out)
    win.close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(Path(tempfile.gettempdir()) / "ippk_tour"))
