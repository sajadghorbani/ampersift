"""Script runtime: the thread a script runs on, its stop token, its output and the ``Host`` it acts on. Qt-free.

A ``ScriptRun`` executes source code on a worker thread of its own. The ``ampersift`` functions look up the run of the calling thread
(``current_run``) to honour its stop request and to reach its ``Host``; ``print`` and ``sys.stderr`` output of that thread goes to the run's
``on_output`` callback while it runs (``_Router`` stands in for ``sys.stdout`` / ``sys.stderr`` as long as a run is active and hands every
other thread's output to the stream it replaced).

Stopping is cooperative first: ``stop()`` sets the run's stop event, and every ``ampersift`` call, ``sleep`` and ``wait_until`` raises
``ScriptStopped`` from it. A script that calls none of them (``while True: pass``) is interrupted by raising ``ScriptStopped`` in its
thread asynchronously after ``stop_grace_s``; a script blocked inside a C call stops when the call returns. ``ScriptStopped`` is
delivered once - the code that handles it (``finally``, ``except ScriptStopped``) keeps working with ``ampersift`` - and raised
again only if the script is still running ``cleanup_grace_s`` later.
"""
from __future__ import annotations

import ctypes
import io
import os
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

IDLE, RUNNING, FINISHED, STOPPED, ERROR = "idle", "running", "finished", "stopped", "error"
MAX_KEPT_CHARS = 1_000_000                        # output a run keeps for ``stdout_text`` / ``stderr_text`` / ``info_text``
MAX_NOTES = 20                                    # notes ("wrote <path>") a run lists before it goes quiet


class ScriptError(Exception):
    """Base class of the errors the ``ampersift`` module raises."""


class DeviceError(ScriptError):
    """A device refused or could not do what was asked. ``message`` says what happened, ``hint`` what to try."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(f"{message} {hint}".strip())
        self.message, self.hint = message, hint


class ScriptStopped(BaseException):
    """Raised inside a script when its run is stopped. A ``BaseException``: ``except Exception`` in a script does not swallow it."""


for _cls in (ScriptError, DeviceError, ScriptStopped):       # (a traceback names them as a script knows them: ampersift.DeviceError)
    _cls.__module__ = "ampersift"


class Host:
    """What the ``ampersift`` module acts on: the application context (``ui.context.AppContext``), the GUI thread and, when there is
    one, the main window. This base class runs everything on the calling thread (a script with no GUI, a test); ``scripting.host.QtHost``
    marshals ``call_gui`` onto the Qt thread."""

    def __init__(self, ctx, window=None) -> None:
        self.ctx = ctx
        self._window = window

    @property
    def window(self):
        w = self._window() if callable(self._window) else self._window
        return w

    def on_gui_thread(self) -> bool:
        return True

    def call_gui(self, fn: Callable, *args, **kwargs):
        """Run ``fn(*args, **kwargs)`` on the GUI thread and return its result (or raise its exception)."""
        return fn(*args, **kwargs)


# ------------------------------------------------------------------------------------------------------ failures
@dataclass
class Failure:
    """Why a run ended with an error: the exception, the script line it happened at and the traceback as the console shows it."""
    kind: str
    message: str
    line: Optional[int]
    text: str


_PKG_DIR = os.path.dirname(os.path.abspath(__file__))


def _internal(filename: str) -> bool:
    """Frames of the scripting package itself are left out of a script's traceback."""
    try:
        return os.path.dirname(os.path.abspath(filename)) == _PKG_DIR
    except (OSError, ValueError):
        return False


def _drop_internal(te: traceback.TracebackException) -> None:
    te.stack = traceback.StackSummary.from_list([f for f in te.stack if not _internal(f.filename)])
    for nxt in (te.__cause__, te.__context__):
        if nxt is not None:
            _drop_internal(nxt)


def format_failure(exc: BaseException, filename: str) -> Failure:
    """The traceback of ``exc`` without the frames of the runner and of the ``ampersift`` module, and the script line it ended at."""
    te = traceback.TracebackException(type(exc), exc, exc.__traceback__)
    _drop_internal(te)
    line = None
    for f in te.stack:
        if f.filename == filename and f.lineno:
            line = f.lineno
    if isinstance(exc, SyntaxError) and exc.filename == filename and exc.lineno:
        line = exc.lineno
    return Failure(type(exc).__name__, str(exc), line, "".join(te.format()))


# --------------------------------------------------------------------------------------------- thread registry
_tls = threading.local()
_runs: List["ScriptRun"] = []
_runs_lock = threading.Lock()
_default_host: Optional[Host] = None


def current_run() -> Optional["ScriptRun"]:
    """The run the calling thread belongs to (a script's own thread, or a thread started with ``ampersift.thread``)."""
    return getattr(_tls, "run", None)


def check_stop() -> None:
    """Raise ``ScriptStopped`` once when the calling thread's script was asked to stop (cleanup code after it runs undisturbed)."""
    run = getattr(_tls, "run", None)
    if run is not None:
        run.check()


@dataclass
class Options:
    """What a script can switch: ``auto_connect`` (a call that needs a connected device connects it first) and ``connect_timeout`` (seconds
    to wait for it). Each run has its own, so a script's choice ends with it; threads outside any script share the default ones."""
    auto_connect: bool = True
    connect_timeout: float = 10.0


_default_options = Options()


def options() -> Options:
    """The options of the calling script, or the default ones."""
    run = getattr(_tls, "run", None)
    return run.options if run is not None else _default_options


def bind_host(host: Optional[Host]) -> None:
    """The host the ``ampersift`` calls of threads outside any script use (the Python console, a test); the default options start over."""
    global _default_host
    _default_host = host
    _default_options.auto_connect, _default_options.connect_timeout = True, 10.0


def current_host() -> Host:
    """The host of the calling script - or the bound one - after a stop check: every ``ampersift`` call is a stop point."""
    run = getattr(_tls, "run", None)
    if run is not None:
        run.check()
        return run.host
    if _default_host is None:
        raise ScriptError("ampersift is not attached to an application: run the script from the Scripts tab, or bind a host first.")
    return _default_host


def active_runs() -> List["ScriptRun"]:
    with _runs_lock:
        return [r for r in _runs if r.alive]


def stop_all(timeout: float = 3.0) -> bool:
    """Ask every running script to stop and wait up to ``timeout`` seconds in all; True when none is left."""
    runs = active_runs()
    for r in runs:
        r.stop()
    end = time.monotonic() + timeout
    for r in runs:
        r.join(max(0.0, end - time.monotonic()))
    return not active_runs()


# ----------------------------------------------------------------------------------------------- stdout routing
class _Router(io.TextIOBase):
    """``sys.stdout`` / ``sys.stderr`` while scripts run: a script thread's text goes to its run, anything else to ``fallback``."""

    def __init__(self, stream: str, fallback) -> None:
        super().__init__()
        self._stream, self._fallback = stream, fallback

    encoding = "utf-8"
    errors = "replace"

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def write(self, s) -> int:
        run = getattr(_tls, "run", None)
        if run is not None:
            run._emit(self._stream, str(s))
        elif self._fallback is not None:
            self._fallback.write(s)
        return len(s)

    def flush(self) -> None:
        if getattr(_tls, "run", None) is None and self._fallback is not None:
            try:
                self._fallback.flush()
            except (OSError, ValueError):
                pass


class _NoInput(io.TextIOBase):
    """``sys.stdin`` while scripts run: ``input()`` would block the thread on a terminal nobody is typing in."""

    def readable(self) -> bool:
        return True

    def readline(self, size: int = -1) -> str:
        if getattr(_tls, "run", None) is None:
            raise EOFError("no input")
        raise ScriptError("input() is not available in Ampersift scripts: set values in the script, or read a device or a file.")

    read = readline


_router_lock = threading.Lock()
_router_users = 0
_routers = {"stdout": _Router("stdout", None), "stderr": _Router("stderr", None), "stdin": _NoInput()}
_router_saved: Dict[str, object] = {}


def _router_hook() -> None:
    """Put the routers in place of the standard streams - again if something replaced them since (a test runner's capture)."""
    for name, router in _routers.items():
        current = getattr(sys, name)
        if current is not router:
            _router_saved[name] = current
            if name != "stdin":
                router._fallback = current
            setattr(sys, name, router)


def _router_acquire() -> None:
    global _router_users
    with _router_lock:
        _router_users += 1
        _router_hook()


def _router_release() -> None:
    global _router_users
    with _router_lock:
        _router_users -= 1
        if _router_users == 0:
            for name, router in _routers.items():
                if getattr(sys, name) is router and name in _router_saved:
                    setattr(sys, name, _router_saved.pop(name))


def _async_raise(thread_id: int, exc_type: type) -> bool:
    n = ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), ctypes.py_object(exc_type))
    if n > 1:                                      # more than one thread state was hit: undo
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), None)
        return False
    return n == 1


# ------------------------------------------------------------------------------------------------------ the run
class ScriptRun:
    """One execution of a script on its own thread.

    ``on_output(stream, text)`` (``"stdout"`` / ``"stderr"``) and ``on_state(state)`` are called on the script's thread - a GUI adapter
    queues them onto its own. ``state`` is ``idle``, ``running``, then ``finished`` (the script returned or called ``sys.exit``),
    ``stopped`` (``stop()``) or ``error`` (``failure`` says why); ``namespace`` is the script's globals after it ended."""

    def __init__(self, host: Host, source: str, filename: str = "<script>", *, name: str = "",
                 on_output: Optional[Callable[[str, str], None]] = None, on_state: Optional[Callable[[str], None]] = None,
                 stop_grace_s: float = 1.0, cleanup_grace_s: float = 10.0, argv: Optional[List[str]] = None) -> None:
        self.host, self.source, self.filename = host, source, filename
        self.name = name or (os.path.basename(filename) if not filename.startswith("<") else "script")
        self.on_output, self.on_state = on_output, on_state
        self.stop_grace_s = float(stop_grace_s)
        self.cleanup_grace_s = float(cleanup_grace_s)
        self.state = IDLE
        self.failure: Optional[Failure] = None
        self.namespace: Dict = {}
        self.stop_event = threading.Event()
        self.started_at = 0.0
        self.ended_at = 0.0
        self.script_dir = "" if filename.startswith("<") else os.path.dirname(os.path.abspath(filename))
        self.script_path = "" if filename.startswith("<") else os.path.abspath(filename)
        self.argv = list(argv) if argv is not None else [self.script_path]     # (what ``ampersift.args()`` gives: the script, then its arguments)
        self._thread: Optional[threading.Thread] = None
        self._cleanups: List[Callable[[], None]] = []
        self._finishing = False
        self._delivered = False
        self._delivered_at = 0.0
        self._text = {"stdout": [], "stderr": [], "info": []}
        self._notes = 0
        self._chars = 0
        self._lock = threading.Lock()
        self.options = Options()
        self.cases: List[Dict[str, Any]] = []                                  # the test cases and values the script recorded (``ampersift.report``)
        self.metrics: List[Dict[str, Any]] = []

    # ---- state
    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def stop_requested(self) -> bool:
        return self.stop_event.is_set()

    @property
    def elapsed_s(self) -> float:
        if not self.started_at:
            return 0.0
        return (self.ended_at or time.monotonic()) - self.started_at

    @property
    def stdout_text(self) -> str:
        return "".join(self._text["stdout"])

    @property
    def stderr_text(self) -> str:
        return "".join(self._text["stderr"])

    @property
    def info_text(self) -> str:
        """The notes the application made for this run (``wrote <path>``): shown dim in the console, not part of the script's output."""
        return "".join(self._text["info"])

    def note(self, text: str) -> None:
        """A line from the application itself; after ``MAX_NOTES`` the run says so once and stays quiet (a loop of exports)."""
        self._notes += 1
        if self._notes <= MAX_NOTES:
            self._emit("info", text + "\n")
        elif self._notes == MAX_NOTES + 1:
            self._emit("info", "(more files were written; they are not listed here)\n")

    # ---- control
    def start(self) -> "ScriptRun":
        if self._thread is not None:
            raise RuntimeError("a ScriptRun can be started once")
        self._thread = threading.Thread(target=self._main, name=f"script:{self.name}", daemon=True)
        self.state = RUNNING
        self.started_at = time.monotonic()
        with _runs_lock:
            _runs.append(self)
        self._notify(RUNNING)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Ask the script to stop (idempotent). See the module doc for what interrupts it and when."""
        if not self.alive or self.stop_event.is_set():
            return
        self.stop_event.set()
        threading.Thread(target=self._escalate, name=f"stop:{self.name}", daemon=True).start()

    def join(self, timeout: Optional[float] = None) -> bool:
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
        return not self.alive

    def add_cleanup(self, fn: Callable[[], None]) -> None:
        """``fn`` runs when the script ends, however it ends (a sweep it started is stopped there)."""
        with self._lock:
            self._cleanups.append(fn)

    # ---- helpers for the thread (and for ``ampersift.thread``)
    def adopt_current_thread(self) -> None:
        _tls.run = self

    def release_current_thread(self) -> None:
        if getattr(_tls, "run", None) is self:
            _tls.run = None

    @property
    def should_stop(self) -> bool:
        """A stop was requested and not yet delivered to the script (``ScriptStopped`` is raised once, so that the ``finally`` blocks
        and ``except ScriptStopped`` handlers that tidy up can still use ``ampersift``)."""
        return self.stop_event.is_set() and not self._delivered

    def check(self) -> None:
        if self.should_stop:
            self._delivered, self._delivered_at = True, time.monotonic()
            raise ScriptStopped()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            if self._delivered:
                time.sleep(seconds)
            else:
                self.stop_event.wait(seconds)
        self.check()

    # ---- internals
    def _notify(self, state: str) -> None:
        if self.on_state is not None:
            try:
                self.on_state(state)
            except Exception:
                pass

    def _emit(self, stream: str, text: str) -> None:
        if not text:
            return
        with self._lock:
            if self._chars < MAX_KEPT_CHARS:
                self._text[stream].append(text)
                self._chars += len(text)
        if self.on_output is not None:
            try:
                self.on_output(stream, text)
            except Exception:
                pass

    def _escalate(self) -> None:
        t = self._thread
        if t is None:
            return
        t.join(self.stop_grace_s)
        for _ in range(400):
            if not t.is_alive() or self._finishing or t.ident is None:
                return
            if not self._delivered or time.monotonic() - self._delivered_at > self.cleanup_grace_s:
                self._delivered, self._delivered_at = True, time.monotonic()
                _async_raise(t.ident, ScriptStopped)
            t.join(0.25)

    def _run_cleanups(self) -> None:
        with self._lock:
            fns, self._cleanups = self._cleanups, []
        for fn in reversed(fns):
            try:
                fn()
            except BaseException as exc:                  # (a cleanup must not hide how the script ended)
                self._emit("stderr", f"[cleanup failed: {type(exc).__name__}: {exc}]\n")

    def _execute(self) -> str:
        try:
            code = compile(self.source, self.filename, "exec", dont_inherit=True)
            ns: Dict = {"__name__": "__main__"}
            if self.script_path:
                ns["__file__"] = self.script_path
            self.namespace = ns
            exec(code, ns)
        except ScriptStopped:
            return STOPPED
        except SystemExit as exc:
            if exc.code not in (None, 0):
                self._emit("stderr", f"[the script exited with {exc.code!r}]\n")
        except BaseException as exc:                      # (KeyboardInterrupt included: a script ends visibly, never silently)
            self.failure = format_failure(exc, self.filename)
            self._emit("stderr", self.failure.text)
            return ERROR
        return FINISHED

    def _main(self) -> None:
        _tls.run = self
        _router_acquire()
        inserted = bool(self.script_dir) and self.script_dir not in sys.path
        if inserted:
            sys.path.insert(0, self.script_dir)
        try:
            final = self._execute()
        except ScriptStopped:                             # (the asynchronous stop arrived between two statements)
            final = STOPPED
        self._finishing = True
        done: set = set()
        for _ in range(5):                                # (each step runs once, even when a late stop interrupts the sequence)
            try:
                if "cleanups" not in done:
                    done.add("cleanups")
                    self._run_cleanups()
                if "path" not in done:
                    done.add("path")
                    if inserted and self.script_dir in sys.path:
                        sys.path.remove(self.script_dir)
                if "router" not in done:
                    done.add("router")
                    _router_release()
                if "state" not in done:
                    done.add("state")
                    _tls.run = None
                    self.stop_event.set()                 # (threads of the script are asked to stop with it)
                    self.ended_at = time.monotonic()
                    self.state = final
                    with _runs_lock:
                        if self in _runs:
                            _runs.remove(self)
                    self._notify(final)
                return
            except ScriptStopped:
                continue


def run_script(host: Host, source: str, filename: str = "<script>", timeout: Optional[float] = None, **kw) -> ScriptRun:
    """Run a script to its end on its own thread and wait for it (headless use and tests; the GUI starts runs with ``ScriptRun``)."""
    run = ScriptRun(host, source, filename, **kw).start()
    run.join(timeout)
    return run


# ------------------------------------------------------------------------------------------ calls for scripts
def sleep(seconds: float) -> None:
    """Wait ``seconds`` (a stop request ends the wait at once)."""
    run = getattr(_tls, "run", None)
    if run is not None:
        run.sleep(float(seconds))
    elif seconds > 0:
        time.sleep(float(seconds))


def wait_until(predicate: Callable[[], object], timeout: Optional[float] = None, interval: float = 0.05,
               raise_on_timeout: bool = False, what: str = ""):
    """Call ``predicate()`` every ``interval`` seconds until it returns something true and return that. After ``timeout`` seconds
    (None: never) it returns False - or raises ``TimeoutError`` with ``raise_on_timeout``. A stop request ends the wait."""
    end = None if timeout is None else time.monotonic() + float(timeout)
    while True:
        check_stop()
        value = predicate()
        if value:
            return value
        if end is not None and time.monotonic() >= end:
            if raise_on_timeout:
                raise TimeoutError(f"timed out after {float(timeout):g} s waiting for {what or 'the condition'}")
            return False
        sleep(interval if end is None else max(0.0, min(interval, end - time.monotonic())))


def note(text: str) -> None:
    """Say something in the console of the calling script, dim, apart from its output (nothing outside a script)."""
    run = getattr(_tls, "run", None)
    if run is not None:
        run.note(text)


def stopped() -> bool:
    """True once the script was asked to stop (``while not ampersift.stopped():`` loops end cleanly)."""
    run = getattr(_tls, "run", None)
    return run is not None and run.stop_event.is_set()
