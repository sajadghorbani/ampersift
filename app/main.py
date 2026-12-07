"""Application entry point: ``python -m app`` (or ``python -m app.main``)."""
from __future__ import annotations

import argparse
import sys


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="ippk", description="Multi-device PPK2 power profiling and UART analysis")
    p.add_argument("--simulate", action="store_true",
                   help="start with 2 simulated PPK2 and 2 simulated UART sources, connected (no hardware needed)")
    p.add_argument("--open", metavar="RECORDING_DIR", help="open a recording folder at startup")
    p.add_argument("--no-restore", action="store_true", help="do not restore the previous workspace layout")
    p.add_argument("--config-dir", metavar="DIR", help="use this configuration directory")
    p.add_argument("--headless", action="store_true",
                   help="no window on this computer (Qt 'offscreen'); combine with --web to use the application from a browser")
    f = p.add_argument_group("one tab or one card only", "open a window that shows just that (no tab bar, and no device list unless --sidebar)")
    f.add_argument("--tab", metavar="TAB", help="a ready-made tab (scope, sweep, widgets, battery, dashboard ...; see --list) or a tab of the saved layout by name")
    f.add_argument("--panel", metavar="TYPE", help="one card of this type fills the window (scope, eye, w_gauge, power_chart ...; see --list)")
    f.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="an option of the --panel card, e.g. --set channel=CH2 --set bit_rate=1e6 (repeat it); values are read as JSON, else as text")
    f.add_argument("--device", metavar="NAME", help="the source the card follows and connects (a name or id from the saved sources)")
    f.add_argument("--sidebar", action="store_true", help="keep the device list in a --tab / --panel window")
    f.add_argument("--fullscreen", action="store_true", help="start full screen")
    f.add_argument("--list", action="store_true", help="print the tabs and card types --tab and --panel accept, and the saved sources, then exit")
    c = p.add_argument_group("control API", "let another program or script drive the application through a WebSocket (JSON-RPC over the "
                                            "ampersift module; see docs/CONTROL_API.md). It listens on this computer only unless --api-host says otherwise")
    c.add_argument("--api", nargs="?", const=8766, type=int, metavar="PORT", help="start the control API on PORT (default 8766; 0 = any free port)")
    c.add_argument("--serve", action="store_true", help="no window and no script: just the control API (implies --api), until Ctrl+C")
    c.add_argument("--api-host", default="127.0.0.1", metavar="ADDR", help="address to listen on: 127.0.0.1 = this computer only (default), 0.0.0.0 = the network")
    c.add_argument("--api-token", metavar="TOKEN", help="the token a connection must give (at least 8 characters). Better: AMPERSIFT_API_TOKEN or "
                                                         "--api-token-file; if none is given a random token is generated and printed")
    c.add_argument("--api-token-file", metavar="FILE", help="read the token from the first line of FILE")
    c.add_argument("--api-read-only", action="store_true", help="connections may look but not change anything")
    c.add_argument("--api-cert", metavar="FILE", help="TLS certificate (PEM): serve wss://")
    c.add_argument("--api-key", metavar="FILE", help="TLS private key (PEM) for --api-cert")
    c.add_argument("--api-origin", action="append", metavar="ORIGIN", help="a browser origin that may connect besides this computer's (repeat; * = any)")
    r = p.add_argument_group("script runner", "run a Python script with `import ampersift` and no window; arguments after the script go to it "
                                              "(ampersift.args()); exit code 0 done, 1 error, 2 usage, 124 timeout, 130 Ctrl+C")
    r.add_argument("--run", metavar="SCRIPT.py", help="run this script, then exit")
    r.add_argument("--timeout", type=float, metavar="SECONDS", help="stop the script after this long (exit code 124)")
    r.add_argument("--report", metavar="FILE", help="write a CI report when the script ends: JUnit XML for a .xml file, JSON otherwise (the test cases and values the "
                                                    "script recorded with ampersift.report, how it ended, its output); the exit code is 3 when a case did not pass")
    m = p.add_argument_group("publishing", "send the application's numbers to Prometheus (a scrape endpoint) or an MQTT broker; works in a window, with --serve and with --run")
    m.add_argument("--metrics", nargs="?", const=9109, type=int, metavar="PORT", help="serve Prometheus metrics at http://ADDR:PORT/metrics (default port 9109; 0 = any free port)")
    m.add_argument("--metrics-host", default="127.0.0.1", metavar="ADDR", help="address to listen on: 127.0.0.1 = this computer only (default); another address needs a token")
    m.add_argument("--metrics-token", metavar="TOKEN", help="the bearer token a scrape must send (at least 8 characters). Better: AMPERSIFT_METRICS_TOKEN or --metrics-token-file")
    m.add_argument("--metrics-token-file", metavar="FILE", help="read the token from the first line of FILE")
    m.add_argument("--mqtt", metavar="BROKER", help="publish to an MQTT broker: host, host:1883, mqtt://host or mqtts://host (TLS)")
    m.add_argument("--mqtt-topic", metavar="TOPIC", help="topic prefix (default ampersift)")
    m.add_argument("--mqtt-interval", type=float, metavar="SECONDS", help="seconds between publishes of the channel values (default 1)")
    m.add_argument("--mqtt-user", metavar="NAME", help="user name for the broker")
    m.add_argument("--mqtt-password-file", metavar="FILE", help="read the broker password from the first line of FILE (or set AMPERSIFT_MQTT_PASSWORD)")
    m.add_argument("--mqtt-tls", action="store_true", help="use TLS (the same as mqtts://)")
    m.add_argument("--mqtt-retain", action="store_true", help="ask the broker to keep the latest message of every topic")
    u = p.add_argument_group("unattended", "for --serve on a rig nobody watches: a recording that rolls over by itself, and failed sources connected again")
    u.add_argument("--record", nargs="?", const="rig", metavar="NAME", help="record every source from the start, in recordings named NAME (default rig) and the time")
    u.add_argument("--record-every", type=float, metavar="HOURS", help="start a new recording every HOURS hours (default 24; 0 = never; at least 1 minute)")
    u.add_argument("--record-keep", type=int, metavar="N", help="keep only the newest N recordings --record made, delete the older (default 0 = keep all; nothing else is ever deleted)")
    u.add_argument("--reconnect", nargs="?", const=30.0, type=float, metavar="SECONDS", help="connect a source again that failed and gave up, every SECONDS (default 30)")
    w = p.add_argument_group("browser view", "serve the application's picture to web browsers (and take their mouse / keyboard)")
    w.add_argument("--web", nargs="?", const=8765, type=int, metavar="PORT",
                   help="start the browser view on PORT (default 8765; 0 = any free port)")
    w.add_argument("--web-host", default="127.0.0.1", metavar="ADDR",
                   help="address to listen on: 127.0.0.1 = this computer only (default), 0.0.0.0 = the whole network")
    w.add_argument("--web-password", metavar="PASSWORD",
                   help="password for the browser view (at least 8 characters). Better: set AMPERSIFT_WEB_PASSWORD or use "
                        "--web-password-file; if none is given a random password is generated and printed")
    w.add_argument("--web-password-file", metavar="FILE", help="read the password from the first line of FILE")
    w.add_argument("--web-view-only", action="store_true", help="the browser can look but not click or type")
    w.add_argument("--web-cert", metavar="FILE", help="TLS certificate (PEM): serve HTTPS")
    w.add_argument("--web-key", metavar="FILE", help="TLS private key (PEM) for --web-cert")
    w.add_argument("--web-fps", type=float, default=8.0, metavar="N", help="most frames per second sent to browsers (default 8)")
    w.add_argument("--web-quality", type=int, default=80, metavar="N", help="JPEG quality 30-95 (default 80)")
    w.add_argument("--web-size", metavar="WxH", help="window size, e.g. 1600x900 (default with --headless: 1536x960)")
    argv = list(sys.argv[1:] if argv is None else argv)
    script_args: list = []
    for i, token in enumerate(argv):                                  # everything after --run SCRIPT is the script's, whatever it looks like
        if token == "--run" and i + 1 < len(argv):
            argv, script_args = argv[:i + 2], argv[i + 2:]
            break
        if token.startswith("--run="):
            argv, script_args = argv[:i + 1], argv[i + 1:]
            break
    ns = p.parse_args(argv)
    ns.script_args = script_args
    return ns


def _drop_offscreen_notices(qtcore) -> None:
    """The offscreen platform plugin prints "This plugin does not support ..." for every window manager feature it lacks
    (size hints, raise, keyboard grab) each time a window or menu opens; they carry no information. Other messages pass."""
    def handler(_kind, _context, message: str) -> None:
        if not message.startswith("This plugin does not support"):
            print(message, file=sys.stderr, flush=True)
    qtcore.qInstallMessageHandler(handler)


def web_options(args, parser=None):
    """Turn the command line (and AMPERSIFT_WEB_PASSWORD) into WebOptions; errors via ``parser.error`` or ValueError."""
    import os
    from .web import WebOptions, password_problem

    def fail(msg):
        if parser is not None:
            parser.error(msg)
        raise ValueError(msg)

    password = args.web_password or ""
    if not password and args.web_password_file:
        try:
            with open(args.web_password_file, encoding="utf-8") as fh:
                password = fh.readline().strip()
        except OSError as exc:
            fail(f"cannot read --web-password-file: {exc}")
    if not password:
        password = os.environ.get("AMPERSIFT_WEB_PASSWORD", "")
    if password:
        problem = password_problem(password)
        if problem:
            fail(problem)
    if bool(args.web_cert) != bool(args.web_key):
        fail("--web-cert and --web-key must be given together")
    for f in (args.web_cert, args.web_key):
        if f and not os.path.isfile(f):
            fail(f"file not found: {f}")
    if not 0 <= args.web <= 65535:
        fail("--web PORT must be between 0 and 65535")
    if not 0.5 <= args.web_fps <= 30:
        fail("--web-fps must be between 0.5 and 30")
    return WebOptions(port=args.web, host=args.web_host, password=password, view_only=args.web_view_only,
                      cert=args.web_cert, key=args.web_key, fps=args.web_fps, quality=args.web_quality)


def parse_size(text):
    try:
        w, h = text.lower().split("x")
        w, h = int(w), int(h)
        if not (320 <= w <= 4096 and 240 <= h <= 4096):
            raise ValueError
        return w, h
    except ValueError:
        raise ValueError("--web-size must look like 1600x900 (between 320x240 and 4096x4096)")


def _set_windows_app_id() -> None:
    """Without its own AppUserModelID Windows files the window under python.exe: wrong taskbar icon and grouping."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Ampersift.PowerUartAnalyzer.2")
        except Exception:
            pass


class _Splash:
    """A small modern start-up card (rounded navy tile, the app mark, a progress bar), shown at once before the heavy modules load.
    Painted with plain Qt only, so it needs nothing from the ui package; ``step`` moves the bar and ``finish`` closes it."""
    W, H = 440, 220

    def __init__(self, app, name: str, tagline: str) -> None:
        from PyQt6 import QtCore, QtWidgets
        self.app, self.name, self.tagline = app, name, tagline
        self.splash = QtWidgets.QSplashScreen(self._render("Starting…", 0.05),
                                              QtCore.Qt.WindowType.WindowStaysOnTopHint | QtCore.Qt.WindowType.FramelessWindowHint)
        self.splash.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.splash.show()
        app.processEvents()

    def _render(self, text: str, frac: float):
        from PyQt6 import QtCore, QtGui
        dpr = 2.0
        pm = QtGui.QPixmap(int(self.W * dpr), int(self.H * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(QtCore.Qt.GlobalColor.transparent)
        p = QtGui.QPainter(pm)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        card = QtCore.QRectF(1, 1, self.W - 2, self.H - 2)
        g = QtGui.QLinearGradient(0, 0, 0, self.H)
        g.setColorAt(0, QtGui.QColor("#13234a"))
        g.setColorAt(1, QtGui.QColor("#091022"))
        p.setBrush(g)
        p.setPen(QtGui.QPen(QtGui.QColor("#24406f"), 1))
        p.drawRoundedRect(card, 16, 16)
        # the mark: a navy tile with a flat sleep line and a wake-up spike
        tile = QtCore.QRectF(self.W / 2 - 30, 34, 60, 60)
        p.setBrush(QtGui.QColor("#0b1427"))
        p.setPen(QtGui.QPen(QtGui.QColor("#2f7bff"), 1.5))
        p.drawRoundedRect(tile, 14, 14)
        pen = QtGui.QPen(QtGui.QColor("#3b8bff"), 3, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap,
                         QtCore.Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        x, y, w, h = tile.x(), tile.y(), tile.width(), tile.height()
        path = QtGui.QPainterPath(QtCore.QPointF(x + w * .16, y + h * .66))
        for fx, fy in ((.36, .66), (.44, .26), (.54, .78), (.62, .66), (.84, .66)):
            path.lineTo(x + w * fx, y + h * fy)
        p.drawPath(path)
        f = self.app.font()
        f.setPointSizeF(19)
        f.setWeight(QtGui.QFont.Weight.DemiBold)
        p.setFont(f)
        p.setPen(QtGui.QColor("#e8eefa"))
        p.drawText(QtCore.QRectF(0, 100, self.W, 34), QtCore.Qt.AlignmentFlag.AlignCenter, self.name)
        f.setPointSizeF(9)
        f.setWeight(QtGui.QFont.Weight.Normal)
        p.setFont(f)
        p.setPen(QtGui.QColor("#8da2c4"))
        p.drawText(QtCore.QRectF(0, 134, self.W, 20), QtCore.Qt.AlignmentFlag.AlignCenter, self.tagline)
        bar = QtCore.QRectF(60, 176, self.W - 120, 4)
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor("#1d3358"))
        p.drawRoundedRect(bar, 2, 2)
        p.setBrush(QtGui.QColor("#3b8bff"))
        p.drawRoundedRect(QtCore.QRectF(bar.x(), bar.y(), bar.width() * max(0.0, min(1.0, frac)), bar.height()), 2, 2)
        p.setPen(QtGui.QColor("#8da2c4"))
        f.setPointSizeF(8)
        p.setFont(f)
        p.drawText(QtCore.QRectF(0, 186, self.W, 20), QtCore.Qt.AlignmentFlag.AlignCenter, text)
        p.end()
        return pm

    def step(self, text: str, frac: float) -> None:
        self.splash.setPixmap(self._render(text, frac))
        self.app.processEvents()

    def finish(self, window) -> None:
        self.splash.finish(window)


def print_listing() -> None:
    """``--list``: what --tab and --panel take, and the sources of the saved configuration."""
    from .config.settings import Settings
    from .ui.workspace import PANEL_TYPES, PRESETS
    print("Tabs (--tab):")
    for key, text in PRESETS.items():
        print(f"  {key:<14} {text}")
    print("\nCards (--panel):")
    for key, (title, _cls) in PANEL_TYPES.items():
        print(f"  {key:<14} {title}")
    settings = Settings()
    settings.load()
    specs = settings.data.get("sources") or []
    print("\nSaved sources (--device):")
    names = [s.get("name", "?") + f"  [{s.get('kind', '?')}]" for s in specs if isinstance(s, dict)]
    print("\n".join(f"  {n}" for n in names) if names else "  (none)")


def run(argv=None) -> int:
    parser_args = parse_args(argv)
    args = parser_args
    import os
    from . import launch
    bad = launch.problems(args)
    if bad:
        for line in bad:
            print(f"error: {line}", file=sys.stderr)
        return 2
    try:
        card_config = launch.parse_settings(args.set)
        control = launch.control_options(args)
        publishers = launch.publish_specs(args)
        unattended = launch.unattended_options(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.config_dir:
        os.environ["IPPK_CONFIG_DIR"] = args.config_dir
    if args.list:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        print_listing()
        return 0
    if args.run:
        from .runner import run_script
        return run_script(args.run, args.script_args, simulate=args.simulate, timeout=args.timeout, control=control, report=args.report, publishers=publishers)
    if args.serve:
        from .runner import serve
        return serve(control, simulate=args.simulate, publishers=publishers, unattended=unattended)
    web_opts = None
    size = None
    if args.web is not None:
        try:
            web_opts = web_options(args)
            size = parse_size(args.web_size) if args.web_size else None
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    elif args.web_size:
        try:
            size = parse_size(args.web_size)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if args.headless:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        if sys.platform == "win32":
            os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
        size = size or (1536, 960)
    from PyQt6 import QtCore, QtWidgets

    if args.headless:
        _drop_offscreen_notices(QtCore)

    from . import __app_name__, __tagline__

    sys.setswitchinterval(0.001)         # the serial readers must get the GIL back quickly while the UI paints
    _set_windows_app_id()
    app = QtWidgets.QApplication(sys.argv[:1])
    app.setApplicationName(__app_name__)
    app.setApplicationDisplayName(__app_name__)
    splash = None if args.headless else _Splash(app, __app_name__, __tagline__)   # the heavy imports below take a moment

    from .config.settings import Settings
    from .ui.context import AppContext
    from .ui.main_window import MainWindow
    from .ui.theme import apply_theme
    from .ui import crash
    if splash:
        splash.step("Loading settings…", 0.55)

    crash.install()                      # an exception in a slot must not abort the process (PyQt6 default)
    apply_theme(app)
    settings = Settings()
    settings.load()
    ctx = AppContext(settings)
    ctx.simulate = args.simulate
    focus = bool(args.tab or args.panel)
    device = None
    if args.device:
        device = launch.find_device(ctx.manager.specs, args.device)
        if device is None:
            have = ", ".join(repr(s.name) for s in ctx.manager.specs.values()) or "none saved"
            print(f"error: no source called {args.device!r} (the saved sources are: {have})", file=sys.stderr)
            return 2
        ctx.set_focus_source(device.id)                 # (the cards follow it)
    if splash:
        splash.step("Building workspace…", 0.75)
    win = MainWindow(ctx, restore_workspace=not args.no_restore and not focus, defer_tabs=True, start_blank=focus)
    if focus:
        try:
            win.show_focus(tab=args.tab or "", panel=args.panel or "", config=card_config, sidebar=args.sidebar)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if size:
        win.resize(*size)
    if args.fullscreen:
        win.showFullScreen()
    else:
        win.show()
    if splash is not None:
        app.processEvents()                  # paint the window before the remaining tabs are built
        splash.finish(win)
    view = None
    if web_opts is not None:
        from .web import start_web
        try:
            view = start_web(win, web_opts)
        except (OSError, ValueError) as exc:
            print(f"error: the browser view could not start: {exc}", file=sys.stderr)
            return 2
        print("Browser view:", flush=True)
        for u in view.urls():
            print(f"  {u}", flush=True)
        if view.generated_password:
            print(f"  password: {view.generated_password}   (generated; pass --web-password to choose your own)", flush=True)
        for w in view.warnings():
            print(f"  warning: {w}", flush=True)
    if args.simulate and not any(s.simulated for s in ctx.manager.specs.values()):
        win.add_demo_sources()
    else:
        for sid, spec in list(ctx.manager.specs.items()):
            if spec.auto_connect or (args.simulate and spec.simulated):
                ctx.manager.connect(sid)
    if device is not None:
        ctx.manager.connect(device.id)
    if control is not None:
        from .control import describe
        try:
            for line in describe(win.start_api(control)):
                print(line, flush=True)
        except (OSError, ValueError) as exc:
            print(f"error: the control API could not start: {exc}", file=sys.stderr)
            return 2
    if publishers:
        from .publish import describe, start_from_specs
        from .scripting.host import host_for
        try:
            for pub in start_from_specs(host_for(ctx), publishers):
                for line in describe(pub):
                    print(line, flush=True)
        except (OSError, ValueError) as exc:
            print(f"error: publishing could not start: {exc}", file=sys.stderr)
            return 2
    if args.open:
        win.open_recording(args.open)
    elif not focus and not args.simulate and not args.headless:
        QtCore.QTimer.singleShot(700, win.maybe_show_getting_started)         # (a first start: the checklist, once the window is up; not in a kiosk or a --web server)
    if args.headless:                                   # Ctrl+C must end a window-less process
        import signal
        signal.signal(signal.SIGINT, lambda *_: app.quit())
        keep = QtCore.QTimer()
        keep.timeout.connect(lambda: None)              # lets the interpreter see the signal while Qt runs
        keep.start(250)
    code = app.exec()
    if view is not None:
        view.stop()
    return code


if __name__ == "__main__":
    sys.exit(run())
