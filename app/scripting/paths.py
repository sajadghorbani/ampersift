"""Paths of the files a script writes and reads.

A path is a ``str`` or a ``pathlib.Path``; ``~`` is the user's home. A **relative** path is resolved against the folder of the script when
it was saved (``ampersift.script_dir()``), otherwise against ``<config dir>/scripts`` - the folder the editor's file dialogs start in -
never against the working directory of the process, which for the installed application is arbitrary. A file that is written gets the
folders above it made first; a path that cannot be written raises ``ScriptError`` with the full path and the reason, and the console
notes the full path of each file written.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Iterator

from .runtime import ScriptError, current_host, current_run, note


def scripts_dir(ctx) -> Path:
    """``<config dir>/scripts``: where the editor's dialogs start and where an unsaved script's relative paths lead."""
    return Path(ctx.settings.path).parent / "scripts"


def base_dir() -> Path:
    """The folder relative paths are resolved against for the calling script (see the module docstring)."""
    host = current_host()
    run = current_run()
    return Path(run.script_dir) if run is not None and run.script_dir else scripts_dir(host.ctx)


def resolve_path(path) -> Path:
    """The absolute path ``path`` stands for in a script: ``~`` expanded, a relative path taken from the script's folder (or
    ``<config dir>/scripts``). Nothing is created."""
    try:
        p = Path(os.fspath(path)).expanduser()
    except TypeError:
        raise ScriptError(f"a path is a str or a pathlib.Path, not {type(path).__name__}") from None
    except RuntimeError as exc:                                   # (``~user`` of nobody)
        raise ScriptError(f"cannot expand the path {path!r}: {exc}") from None
    if "\0" in str(p):
        raise ScriptError(f"{str(p)!r} is not a usable path: it contains a null character")
    if not p.is_absolute():
        p = base_dir() / p
    return Path(os.path.normpath(p))


def _reason(exc: BaseException) -> str:
    return (getattr(exc, "strerror", None) or str(exc) or type(exc).__name__).rstrip(".")


@contextlib.contextmanager
def writing(path, announce: bool = True) -> Iterator[Path]:
    """``with writing(path) as out:`` - ``out`` is the resolved file with its folders made; an ``OSError`` (or an unusable name) in the
    block becomes ``ScriptError`` naming the path, and a successful write is noted in the console."""
    out = resolve_path(path)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ScriptError(f"cannot write {out}: the folder {out.parent} cannot be made ({_reason(exc)})") from None
    try:
        yield out
    except OSError as exc:
        raise ScriptError(f"cannot write {out}: {_reason(exc)}") from None
    if announce:
        note(f"wrote {out}")
