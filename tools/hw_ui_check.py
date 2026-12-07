"""Whole application (real window code, offscreen) with one real PPK2 (ampere mode, read-only): does the UI keep up?

    python tools/hw_ui_check.py COM4 [seconds] [--record] [--tab NAME]

Reports the acquisition rate / exact and estimated drops while the dashboard is refreshing, plus how long the UI thread
spends per refresh and whether the event loop stalls.
"""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_harness import get_app  # noqa: E402

from app.config.settings import Settings  # noqa: E402
from app.devices.specs import KIND_PPK2, Ppk2Params, SourceSpec  # noqa: E402
from app.ui.context import AppContext  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    port = args[0]
    seconds = float(args[1]) if len(args) > 1 else 30.0
    record = "--record" in sys.argv
    app = get_app()
    sys.setswitchinterval(0.001)                 # as in app.main
    if "--noswitch" in sys.argv:
        sys.setswitchinterval(0.005)
    if "--aa" in sys.argv:                       # antialiased drawing, for comparison with the default
        import pyqtgraph as pg
        pg.setConfigOptions(antialias=True)
    tmp = Path(tempfile.mkdtemp(prefix="ippk_hwui_"))
    settings = Settings(tmp / "settings.json")
    settings.prefs["recordings_dir"] = str(tmp / "rec")
    for a in sys.argv:
        if a.startswith("--hz="):
            settings.prefs["refresh_hz"] = int(a[5:])
    ctx = AppContext(settings)
    spec = SourceSpec.new(KIND_PPK2, f"PPK2@{port}")
    spec.params = Ppk2Params(port=port, mode="ampere").to_dict()
    ctx.manager.add(spec)
    win = MainWindow(ctx, restore_workspace=False)
    win.resize(*((2560, 1400) if "--big" in sys.argv else (1536, 1024)))
    win.show()
    win.sidebar.rebuild()
    ctx.manager.connect(spec.id)
    t0 = time.time()
    while time.time() - t0 < 10 and ctx.manager.snapshot()[spec.id].state.value != "running":
        app.processEvents()
        time.sleep(0.05)
    print("state:", ctx.manager.snapshot()[spec.id].state.value, "| ampere mode, read-only")
    if "--devtab" in sys.argv:
        win.tabs.open_device_tab(spec.id)
    if "--devices" in sys.argv:
        win.tabs.new_tab(preset="devices")
    if "--aa" in sys.argv:
        pass
    if record:
        ctx.start_recording("hwui")
    stalls, last = [], time.perf_counter()
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        now = time.perf_counter()
        stalls.append(now - last)
        last = now
        time.sleep(0.002)
    if "--probe" in sys.argv:
        import pyqtgraph as pg
        from PyQt6 import QtGui
        for panel in win.tabs.current_tab().panels():
            for it in panel.glw.scene().items() if hasattr(panel, "glw") else []:
                if isinstance(it, pg.PlotCurveItem):
                    xs = it.xData
                    t = time.perf_counter()
                    img = QtGui.QImage(max(200, panel.glw.width()), max(200, panel.glw.height()), QtGui.QImage.Format.Format_ARGB32)
                    pnt = QtGui.QPainter(img)
                    it.paint(pnt, None, None)
                    pnt.end()
                    print(f"  {panel.title[:22]:22s} curve pts={0 if xs is None else len(xs):6d} paint {(time.perf_counter() - t) * 1e3:6.1f} ms "
                          f"pen={it.opts['pen'].widthF() if hasattr(it.opts['pen'], 'widthF') else '?'} cosmetic={it.opts['pen'].isCosmetic()}")
    snap = ctx.manager.snapshot()[spec.id]
    print(f"rate {snap.rate_hz:,.0f} Sa/s | dropped exact {snap.dropped_exact:,}, estimated {snap.dropped_estimated:,} | "
          f"queue {snap.queue_fill:.0%} | counter {snap.notes.get('counter')}")
    s = sorted(stalls)
    print(f"event-loop gaps: median {s[len(s) // 2] * 1e3:.1f} ms, p95 {s[int(len(s) * .95)] * 1e3:.1f} ms, max {s[-1] * 1e3:.1f} ms")
    st = ctx.live.streams[spec.id]
    print("loss intervals recorded:", len(list(st.losses)), "of which exact:", sum(1 for l in st.losses if l.exact))
    for e in [e for e in ctx.live.errors.snapshot() if e.level in ("warning", "error")][:8]:
        print("  ", e.level, e.code, e.message)
    win.close()
    ctx.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
