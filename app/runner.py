"""Headless modes, with no window at all: ``python -m app --run script.py [arguments]`` runs a Python script with ``import ampersift``, and
``python -m app --serve`` keeps the application running for the control API (``--api`` options) to drive.

The application context is built as for the window - the saved sources, ``--simulate`` for the demo set, ``--config-dir`` for another
configuration. A script runs on its own thread (as in the Scripts tab) while this thread keeps Qt's event loop going for the calls that need it; its
output goes to this process's stdout / stderr, and the exit code says how it ended:

* 0 the script returned (or called ``sys.exit(0)``), 1 it raised (the traceback is printed), 2 the command line or the script file is wrong,
* 3 the script returned but recorded a test case that did not pass (``ampersift.report.case``),
* 124 ``--timeout`` ran out (the script was stopped), 130 Ctrl+C (the script is asked to stop; a second Ctrl+C ends the process).

``--report FILE`` writes what the run left for a CI system when it ends - JUnit XML for a ``.xml`` file, JSON otherwise: the cases and values the script recorded,
how it ended and what it printed.

Calls that need the window (``ampersift.workspace``) say so. Arguments after the script reach it as ``ampersift.args()``. ``--serve`` runs until Ctrl+C.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List, Optional

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_TESTS_FAILED, EXIT_TIMEOUT, EXIT_INTERRUPTED = 0, 1, 2, 3, 124, 130
POLL_MS = 40


def read_script(path: str) -> str:
    """The text of the script file; ``OSError`` / ``UnicodeDecodeError`` for one that cannot be read."""
    return Path(path).expanduser().read_text(encoding="utf-8")


def _boot(simulate: bool):
    """Qt without a screen, the settings, the context (and the demo sources); ``(app, ctx, host)``. The ``ampersift`` module is attached to the host."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    if sys.platform == "win32":
        os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
    for stream in (sys.stdout, sys.stderr):                                    # (a console that cannot show a character must not stop a script)
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    from PyQt6 import QtWidgets

    from .config.settings import Settings
    from .scripting import install_module, runtime
    from .scripting.host import QtHost
    from .ui.context import AppContext

    sys.setswitchinterval(0.001)
    app = QtWidgets.QApplication(sys.argv[:1])
    settings = Settings()
    settings.load()
    ctx = AppContext(settings)
    ctx.simulate = simulate
    if simulate:
        from .ui.demo import add_demo_sources
        add_demo_sources(ctx)
    else:
        for sid, spec in list(ctx.manager.specs.items()):
            if spec.auto_connect:
                ctx.manager.connect(sid)
    install_module()
    host = QtHost(ctx)
    runtime.bind_host(host)
    return app, ctx, host


def _shutdown(ctx, host) -> None:
    from .scripting import runtime
    runtime.bind_host(None)
    runtime.stop_all(3.0)
    host.close()
    try:
        ctx.shutdown()
    except Exception as exc:                                                    # noqa: BLE001
        print(f"warning: shutting down: {exc}", file=sys.stderr)


def _start_control(host, control) -> Optional[object]:
    """Start the control API when ``control`` (``ControlOptions``) is given and print where it listens; None when it is not wanted."""
    if control is None:
        return None
    from .control import describe, start_control
    server = start_control(host, control)
    for line in describe(server):
        print(line, file=sys.stderr, flush=True)
    return server


def _start_publishers(host, specs) -> None:
    """Start the publishers of ``--metrics`` / ``--mqtt`` and say where they send to; ``OSError`` / ``ValueError`` when one cannot start."""
    if not specs:
        return
    from .publish import describe, start_from_specs
    for pub in start_from_specs(host, specs):
        for line in describe(pub):
            print(line, file=sys.stderr, flush=True)


def _start_unattended(ctx, opts) -> None:
    """Start the rolling recording and the watchdog of ``--record`` / ``--reconnect`` and say what runs; ``OSError`` / ``RuntimeError`` / ``ValueError`` when it cannot."""
    if not opts:
        return
    from .unattended import of
    u = of(ctx)
    if opts.get("record"):
        r = opts["record"]
        rolling = u.record(r["name"], r["every_hours"], r["keep"])
        every = f"a new one every {r['every_hours']:g} h" if r["every_hours"] else "no roll-over"
        keep = f", the newest {r['keep']} kept" if r["keep"] else ""
        print(f"Recording: {rolling.status()['path']}  ({every}{keep})", file=sys.stderr, flush=True)
    if opts.get("reconnect"):
        u.reconnect(opts["reconnect"])
        print(f"Reconnecting failed sources every {opts['reconnect']:g} s", file=sys.stderr, flush=True)


def write_report(path: str, run, script: str, script_args: List[str], code: int, how: str, started: float, simulate: bool) -> Optional[str]:
    """Write the CI report of a finished run; None when it was written, else why not."""
    from .analysis import ci_report
    f = run.failure
    failure = None if f is None else {"kind": f.kind, "message": f.message, "line": f.line, "text": f.text}
    doc = ci_report.json_document(script, script_args, how, code, started, run.elapsed_s, run.cases, run.metrics, failure, run.stdout_text, run.stderr_text, simulate)
    try:
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(ci_report.render(doc, str(target)), encoding="utf-8")
    except OSError as exc:
        return f"cannot write the report {path!r}: {exc.strerror or exc}"
    return None


def run_script(script: str, script_args: Optional[List[str]] = None, simulate: bool = False, timeout: Optional[float] = None, control=None,
               report: Optional[str] = None, publishers=None) -> int:
    """Run ``script`` (a path) and return the exit code (see the module doc); ``control`` (``ControlOptions``) also starts the control API, ``report`` (a file
    name) is where the CI report goes and ``publishers`` (``launch.publish_specs``) the Prometheus / MQTT publishers that run meanwhile."""
    try:
        source = read_script(script)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"error: cannot read the script {script!r}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        compile(source, script, "exec")
    except SyntaxError as exc:
        print(f"error: {script}, line {exc.lineno}: {exc.msg}", file=sys.stderr)
        return EXIT_USAGE
    from PyQt6 import QtCore

    from .scripting import runtime
    app, ctx, host = _boot(simulate)
    try:
        server = _start_control(host, control)
    except (OSError, ValueError) as exc:
        print(f"error: the control API could not start: {exc}", file=sys.stderr)
        _shutdown(ctx, host)
        return EXIT_USAGE
    try:
        _start_publishers(host, publishers)
    except (OSError, ValueError) as exc:
        print(f"error: publishing could not start: {exc}", file=sys.stderr)
        if server is not None:
            server.stop()
        _shutdown(ctx, host)
        return EXIT_USAGE
    real_out, real_err = sys.stdout, sys.stderr

    def on_output(stream: str, text: str) -> None:                              # (on the script's thread)
        target = real_out if stream == "stdout" else real_err
        try:
            target.write(text)
            target.flush()
        except (OSError, ValueError):
            pass

    run = runtime.ScriptRun(host, source, os.path.abspath(os.path.expanduser(script)), on_output=on_output,
                            argv=[script, *(script_args or [])])
    result = {"timed_out": False, "interrupted": False}

    def poll() -> None:
        if not run.alive:
            timer.stop()
            app.quit()

    def on_timeout() -> None:
        if run.alive:
            result["timed_out"] = True
            print(f"error: --timeout of {timeout:g} s reached: stopping the script", file=sys.stderr, flush=True)
            run.stop()

    def on_interrupt(*_a) -> None:
        if result["interrupted"]:
            os._exit(EXIT_INTERRUPTED)                                          # a second Ctrl+C: no more waiting
        result["interrupted"] = True
        print("interrupted: stopping the script (Ctrl+C again to end at once)", file=sys.stderr, flush=True)
        run.stop()

    import signal
    signal.signal(signal.SIGINT, on_interrupt)
    timer = QtCore.QTimer()
    timer.timeout.connect(poll)
    timer.start(POLL_MS)
    if timeout:
        QtCore.QTimer.singleShot(int(timeout * 1000), on_timeout)
    import time
    wall_start = time.time()
    run.start()
    app.exec()
    run.join(5.0)
    if run.state == runtime.ERROR:
        code, how = EXIT_ERROR, "error"
    elif result["timed_out"]:
        code, how = EXIT_TIMEOUT, "timeout"
    elif run.state == runtime.STOPPED or result["interrupted"]:
        code, how = EXIT_INTERRUPTED, "interrupted"
    else:
        code, how = EXIT_OK, "finished"
        if any(c.get("passed") is False for c in run.cases):
            code = EXIT_TESTS_FAILED
            n = sum(1 for c in run.cases if c.get("passed") is False)
            print(f"{n} test case{'s' if n != 1 else ''} did not pass", file=sys.stderr, flush=True)
    if report:
        why = write_report(report, run, script, list(script_args or []), code, how, wall_start, simulate)
        if why:
            print(f"error: {why}", file=sys.stderr, flush=True)
            code = code or EXIT_USAGE
    if server is not None:
        server.stop()
    _shutdown(ctx, host)
    return code


def serve(control, simulate: bool = False, publishers=None, unattended=None) -> int:
    """``--serve``: no window and no script - the control API only, and the publishers of ``--metrics`` / ``--mqtt`` - until Ctrl+C (exit code 0) or until the API cannot start
    (2). ``unattended`` (``launch.unattended_options``) is the rolling recording and the watchdog of ``--record`` / ``--reconnect``."""
    from PyQt6 import QtCore

    app, ctx, host = _boot(simulate)
    try:
        server = _start_control(host, control)
    except (OSError, ValueError) as exc:
        print(f"error: the control API could not start: {exc}", file=sys.stderr)
        _shutdown(ctx, host)
        return EXIT_USAGE
    try:
        _start_publishers(host, publishers)
    except (OSError, ValueError) as exc:
        print(f"error: publishing could not start: {exc}", file=sys.stderr)
        if server is not None:
            server.stop()
        _shutdown(ctx, host)
        return EXIT_USAGE
    try:
        _start_unattended(ctx, unattended)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: --record could not start: {exc}", file=sys.stderr)
        if server is not None:
            server.stop()
        _shutdown(ctx, host)
        return EXIT_USAGE
    import signal
    signal.signal(signal.SIGINT, lambda *_a: app.quit())
    keep = QtCore.QTimer()
    keep.timeout.connect(lambda: None)                                          # lets the interpreter see the signal while Qt runs
    keep.start(250)
    app.exec()
    if server is not None:
        server.stop()
    _shutdown(ctx, host)
    return EXIT_OK
