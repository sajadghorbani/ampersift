"""``import ampersift`` - drive the application from a Python script.

    import ampersift as ap

    scope = ap.add_device("scope", simulated=True, connect=True)        # or ap.scope("My scope") for one you configured
    scope.trigger(source="CH1", edge="rise", level=1.5)
    scope.run()
    frame = scope.wait_frame(timeout=5)
    ap.log("peak to peak", scope.measure("CH1")["pk2pk"], "V")

The module is a thin facade over the application (``SourceManager``, the context, the storage layer): ``devices()`` and the typed
accessors (``ppk2``, ``uart``, ``scope``, ``psu`` ...) give handles to the sources, ``channels()`` the numbers they produce,
``events()`` / ``marker()`` / ``annotate()`` the timeline, and the ``sweep``, ``recording``, ``export``, ``workspace``, ``captures``
(capture the scope when something happens), ``power`` (power states, battery life), ``scopetest`` (limit tests, sweeps, logging of a scope) and
``report`` (test results for CI), ``publish`` (Prometheus, MQTT), ``unattended`` (rolling recordings, reconnecting sources) and ``vision`` (LuxProbe decoders and reading
pictures) namespaces the rest. A script runs on a thread of its own, so the interface stays responsive; Stop ends it at its next ``ampersift`` call, ``sleep``
or ``wait_until`` (and, failing that, interrupts it). Everything printed goes to the console of the Scripts tab. The reference is
docs/SCRIPTING.md.
"""
from __future__ import annotations

import sys
import threading
import time
import traceback
from typing import Callable, List, Optional

from .. import __version__
from . import API_VERSION, captures, export, power, profiles, recording, rules, scopetest, sweep, workspace
from . import publishing as publish
from . import reporting as report
from . import unattending as unattended
from . import vision
from .channels import Channel, channel, channels, read
from .devices import (Attenuator, Chamber, Device, FuncGen, Line, LuxProbe, Meter, PowerSource, PowerSupply, Scope, Uart, add_device, attenuator, chamber,
                      connect_all, device, devices, disconnect_all, funcgen, funcgen_settings, luxprobe, meter, otii, ppk2, psu, remove_device, scope, uart)
from .events import EventInfo, annotate, events, marker, now, remove_event, wait_event
from .eyes import Eye, eye
from .paths import resolve_path
from .signals import Signal, signal, signals
from .runtime import (DeviceError, ScriptError, ScriptStopped, check_stop, current_host, current_run, options, sleep, stopped,
                      wait_until)
from .workspace import status

__path__: list = []                                   # (a package, so that ``import ampersift.sweep`` finds the registered submodules)
SUBMODULES = ("sweep", "recording", "export", "workspace", "rules", "profiles", "captures", "power", "scopetest", "report", "publish", "unattended", "vision")

__all__ = [
    # runtime
    "log", "sleep", "wait_until", "stopped", "checkpoint", "thread", "args", "script_path", "script_dir", "status", "now", "auto_connect", "resolve_path",
    "ScriptError", "DeviceError", "ScriptStopped", "API_VERSION", "__version__",
    # devices
    "devices", "device", "add_device", "remove_device", "connect_all", "disconnect_all", "ppk2", "otii", "uart", "meter", "psu",
    "attenuator", "chamber", "scope", "luxprobe", "funcgen", "funcgen_settings", "FuncGen", "Device", "PowerSource", "Uart", "Line", "Meter", "PowerSupply", "Attenuator", "Chamber", "Scope", "LuxProbe",
    # data
    "channels", "channel", "read", "Channel", "signal", "signals", "Signal", "eye", "Eye", "events", "marker", "annotate", "remove_event", "wait_event", "EventInfo",
    # namespaces
    "sweep", "recording", "export", "workspace", "rules", "profiles", "captures", "power", "scopetest", "report", "publish", "unattended", "vision",
    # raw access
    "context", "manager", "call_gui",
]


def log(*args, sep: str = " ", level: str = "info") -> None:
    """Print a line with the time to the console. ``level`` ``"warning"`` or ``"error"`` writes it to the error stream (red)."""
    check_stop()
    t = time.time()
    text = sep.join(str(a) for a in args)
    tag = {"warning": "WARN  ", "error": "ERROR "}.get(level, "")
    line = f"{time.strftime('%H:%M:%S', time.localtime(t))}.{int(t * 1000) % 1000:03d}  {tag}{text}\n"
    (sys.stderr if level in ("warning", "error") else sys.stdout).write(line)


def context():
    """The application context (``ui.context.AppContext``) the script runs against. Raw access for what the facade does not cover: its
    stores are thread safe to read, its Qt objects are not - reach them through ``call_gui``."""
    return current_host().ctx


def manager():
    """The ``SourceManager`` of the live session (``context().manager``): the calls the facade is built on."""
    return current_host().ctx.manager


def call_gui(fn: Callable, *args, **kwargs):
    """Run ``fn(*args, **kwargs)`` on the GUI thread and return its result - the way to touch a widget or a Qt signal from a script."""
    return current_host().call_gui(fn, *args, **kwargs)


def auto_connect(enabled: Optional[bool] = None, timeout: Optional[float] = None) -> bool:
    """Whether a call that needs a connected device connects it first (default True); ``auto_connect(False)`` makes such a call raise
    ``DeviceError`` telling you to ``connect()`` it, ``auto_connect(True)`` turns it back on, ``auto_connect()`` just tells. ``timeout``
    (seconds, default 10) is how long to wait for the device. The choice belongs to the running script and ends with it. Returns the
    value in force. (Unrelated to a source's start-up flag, ``configure(auto_connect=...)``.)"""
    check_stop()
    opts = options()
    if enabled is not None:
        opts.auto_connect = bool(enabled)
    if timeout is not None:
        opts.connect_timeout = float(timeout)
    return opts.auto_connect


def checkpoint() -> None:
    """Raise ``ScriptStopped`` when the script was asked to stop: a stop point for a long loop that calls nothing else."""
    check_stop()


def args() -> List[str]:
    """The command line of the script: its path, then the arguments given after it - ``python -m app --run script.py a b`` gives
    ``[".../script.py", "a", "b"]``; in the Scripts tab just ``[path]`` (``[""]`` for a script that was never saved)."""
    run = current_run()
    return list(run.argv) if run is not None else []


def script_path() -> str:
    """The path of the running script's file ("" when it was never saved)."""
    run = current_run()
    return run.script_path if run is not None else ""


def script_dir() -> str:
    """The folder of the running script's file ("" when it was never saved)."""
    run = current_run()
    return run.script_dir if run is not None else ""


def thread(target: Callable, *args, name: Optional[str] = None, **kwargs) -> threading.Thread:
    """Start ``target(*args, **kwargs)`` on a thread that belongs to the script: its output goes to the console, a stop request reaches
    its ``ampersift`` calls, and it is asked to stop when the script ends. Returns the started thread; ``join()`` it."""
    run = current_run()

    def body() -> None:
        if run is not None:
            run.adopt_current_thread()
        try:
            target(*args, **kwargs)
        except ScriptStopped:
            pass
        except BaseException:
            traceback.print_exc()
        finally:
            if run is not None:
                run.release_current_thread()
    t = threading.Thread(target=body, name=name or f"script-thread:{getattr(target, '__name__', 'task')}", daemon=True)
    t.start()
    return t
