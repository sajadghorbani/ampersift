"""Global exception handling.

PyQt6 calls ``qFatal`` (aborting the process, taking live acquisition and an unsaved recording down with
it) when a Python exception escapes a slot - unless ``sys.excepthook`` has been replaced.  This installs a
hook that writes a crash log next to the settings and shows a non-fatal error dialog.
"""
from __future__ import annotations

import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

from ..config.settings import config_dir

_shown = 0
_last_dialog = 0.0
log_path: Optional[Path] = None


def _write_log(text: str) -> Optional[Path]:
    global log_path
    try:
        d = config_dir()
        d.mkdir(parents=True, exist_ok=True)
        log_path = d / "errors.log"
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n{text}\n")
        return log_path
    except OSError:
        return None


def handle_exception(exc_type, exc, tb, *, show_dialog: bool = True) -> str:
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    sys.stderr.write(text)
    path = _write_log(text)
    global _shown, _last_dialog
    _shown += 1
    now = time.time()
    if show_dialog and now - _last_dialog > 5.0:           # never spam dialogs from a repeating error
        _last_dialog = now
        try:
            from PyQt6 import QtWidgets
            if QtWidgets.QApplication.instance() is not None and threading.current_thread() is threading.main_thread():
                box = QtWidgets.QMessageBox()
                box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
                box.setWindowTitle("Unexpected error")
                box.setText(f"{exc_type.__name__}: {exc}")
                box.setInformativeText("The application keeps running; acquisition and recording are not affected "
                                       "unless noted. The details were written to " + (str(path) if path else "stderr")
                                       + ". Please report this.")
                box.setDetailedText(text)
                box.setModal(False)
                box.show()
                _keep.append(box)
                del _keep[:-3]
        except Exception:
            pass
    return text


_keep: list = []


def install() -> None:
    sys.excepthook = lambda t, e, tb: handle_exception(t, e, tb)

    def thread_hook(args):
        handle_exception(args.exc_type, args.exc_value, args.exc_traceback, show_dialog=False)

    threading.excepthook = thread_hook
