"""Recording: start, pause and stop the recording of every connected source to disk, and open saved recordings.

A recording is a folder in the recordings directory (``folder()``) holding everything the sources delivered, the events and the source
settings (docs/RECORDING_FORMAT.md). Starting one is what ``Record`` does in the application: sources connected later join it.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..storage.recording import STATE_IDLE, open_recording
from .paths import resolve_path
from .runtime import ScriptError, current_host


def state() -> str:
    """``"idle"`` (nothing recorded yet), ``"recording"``, ``"paused"``, ``"stopped"`` or ``"error"``."""
    return current_host().ctx.recording_state()


def active() -> bool:
    """True while a recording runs or is paused."""
    return state() in ("recording", "paused")


def folder() -> Path:
    """The recordings directory."""
    return Path(current_host().ctx.settings.recordings_dir())


def start(name: str = "session") -> Path:
    """Start recording every source (the recording's folder is named after ``name`` and the time). Returns the folder. Raises
    ``ScriptError`` when a recording is already running or the folder cannot be written."""
    host = current_host()
    try:
        return host.call_gui(host.ctx.start_recording, str(name))
    except (OSError, RuntimeError) as exc:
        raise ScriptError(f"cannot start recording: {exc}") from None


def _recorder():
    rec = current_host().ctx.recorder
    if rec is None:
        raise ScriptError("no recording was started")
    return rec


def pause() -> None:
    """Pause the recording (acquisition continues; the paused time is left out)."""
    host = current_host()
    rec = _recorder()
    if rec.state == "recording":
        rec.pause()
        host.call_gui(host.ctx.recording_changed.emit)


def resume() -> None:
    host = current_host()
    rec = _recorder()
    if rec.state == "paused":
        rec.resume()
        host.call_gui(host.ctx.recording_changed.emit)


def stop() -> Optional[Path]:
    """Finish and close the recording; returns its folder (None when none ran)."""
    host = current_host()
    rec = host.ctx.recorder
    if rec is None or rec.state == STATE_IDLE:
        return None
    path = rec.stop()
    host.call_gui(host.ctx.recording_changed.emit)
    return path


def path() -> Optional[Path]:
    """The folder of the current (or last) recording."""
    rec = current_host().ctx.recorder
    return None if rec is None else getattr(rec, "path", None)


def stats() -> Dict[str, Any]:
    """What the recording has written so far (``samples``, ``lines`` ...); empty when none was started."""
    rec = current_host().ctx.recorder
    return {} if rec is None else dict(rec.stats())


def list_recordings() -> List[Path]:
    """The recordings in the recordings directory, oldest first."""
    root = folder()
    if not root.is_dir():
        return []
    return sorted((p for p in root.iterdir() if p.is_dir() and (p / "manifest.json").exists()), key=lambda p: p.name)


@dataclass(frozen=True)
class Recording:
    """An opened recording: ``id`` (its session id: the ``session`` of its channels and events), ``name`` and ``path``."""
    id: str
    name: str
    path: Path


def open(path, show: bool = False) -> Recording:                       # noqa: A001 - ampersift.recording.open
    """Open a recording folder as a session next to the live one (its channels appear in ``ampersift.channels(session=rec.id)``).
    With ``show`` the application also opens its analysis tab. A relative ``path`` is taken from the script's folder (see
    ``ampersift.resolve_path``)."""
    host = current_host()
    path = resolve_path(path)
    try:
        sess = open_recording(str(path))
    except Exception as exc:
        raise ScriptError(f"cannot open the recording {path}: {exc}") from None
    host.call_gui(host.ctx.add_session, sess)
    if show and host.window is not None:
        host.call_gui(host.window._open_recording_tab, sess)
    return Recording(sess.id, sess.name, Path(sess.path) if sess.path else Path(str(path)))


def close(rec) -> None:
    """Close an opened recording (a ``Recording`` or its id)."""
    host = current_host()
    host.call_gui(host.ctx.close_session, getattr(rec, "id", rec))
