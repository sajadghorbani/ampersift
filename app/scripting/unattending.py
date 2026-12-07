"""Running without anyone watching: a recording that rolls over by itself and a watchdog that connects failed sources again.

``unattended.record()`` makes the recording roll over every so often and (with ``keep``) deletes the oldest of the recordings it made; ``unattended.reconnect()`` connects
a source that failed and gave up. Both belong to the application, not to the script that started them, and are the command-line options ``--record`` and ``--reconnect`` of an
unattended ``--serve``. Settings, sources, UART rules and capture rules are saved as you change them, so a restart of ``--serve`` begins where the last run ended.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .. import unattended as _un
from .runtime import ScriptError, check_stop, current_host


def _call(fn, *args):
    host = current_host()
    return host.call_gui(fn, *args)


def record(name: str = "rig", every: float = 24.0, keep: int = 0) -> Dict[str, Any]:
    """Record every source and roll over to a new recording every ``every`` hours (0: never; at least a minute otherwise); the folders are named after ``name`` and the time
    (``recording.folder()`` is where). With ``keep`` the oldest recordings *this call made* beyond the newest ``keep`` are deleted, once finished - nothing else is ever
    deleted, and the limit holds across a restart. A recording that is already running is taken over; one that failed (the disk was full) is started again; one you stop with
    ``recording.stop()`` stays stopped until ``record`` is called again. Replaces an earlier ``record``. Returns ``status()["record"]``."""
    check_stop()
    ctx = current_host().ctx

    def go():
        return _un.of(ctx).record(str(name), float(every), int(keep)).status()
    try:
        return _call(go)
    except ValueError as exc:
        raise ScriptError(str(exc)) from None
    except (OSError, RuntimeError) as exc:
        raise ScriptError(f"cannot start recording: {exc}") from None


def reconnect(every: float = 30.0) -> Dict[str, Any]:
    """Watch the sources and, every ``every`` seconds (at least 1), connect again each one that is in the ``error`` state (failed, not retrying) - when it connects at start or was
    up since the application began. A source you disconnected on purpose is left alone. Returns ``status()["reconnect"]``."""
    check_stop()
    ctx = current_host().ctx

    def go():
        return _un.of(ctx).reconnect(float(every)).status()
    try:
        return _call(go)
    except ValueError as exc:
        raise ScriptError(str(exc)) from None


def stop(which: Optional[str] = None) -> List[str]:
    """Stop ``"record"`` (the recording that runs is finished), ``"reconnect"`` or - without an argument - both; returns what was stopped."""
    check_stop()
    ctx = current_host().ctx
    try:
        return _call(lambda: _un.of(ctx).stop(which))
    except ValueError as exc:
        raise ScriptError(str(exc)) from None


def status() -> Dict[str, Any]:
    """``{"record": ..., "reconnect": ...}`` - None for what is not running. ``record``: `name`, `every_hours`, `keep`, `recording` (its state), `path` (the current folder),
    `rolled` (how often it rolled over), `removed` (how many old recordings were deleted), `recordings` (the folder names this call made that still exist), `last_error`.
    ``reconnect``: `every`, `attempts` and `states` (source id -> state)."""
    check_stop()
    ctx = current_host().ctx
    return _call(lambda: _un.of(ctx).status())
