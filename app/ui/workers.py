"""Run heavy analysis / export / search off the UI thread with progress and cancellation."""
from __future__ import annotations

import traceback
from typing import Any, Callable, Optional

from PyQt6 import QtCore


class _Signals(QtCore.QObject):
    finished = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)
    progress = QtCore.pyqtSignal(float)


class Task(QtCore.QRunnable):
    """``fn(cancel, progress)`` runs in the global thread pool; results are delivered on the UI thread."""

    def __init__(self, fn: Callable[[Callable[[], bool], Callable[[float], None]], Any]) -> None:
        super().__init__()
        self.fn = fn
        self.signals = _Signals()
        self._cancel = False
        self.setAutoDelete(False)
        self.error_trace = ""

    def cancel(self) -> None:
        self._cancel = True

    @property
    def cancelled(self) -> bool:
        return self._cancel

    def run(self) -> None:
        try:
            res = self.fn(lambda: self._cancel, lambda f: self.signals.progress.emit(float(f)))
        except Exception as exc:       # surfaced to the user, never swallowed
            self.error_trace = traceback.format_exc()
            self.signals.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.signals.finished.emit(res)


_ACTIVE: set = set()      # strong references: the pool holds a raw pointer to a QRunnable with autoDelete=False,
                          # so a caller that ignores the returned Task must not let Python free it mid-run


def run_task(fn, on_done: Optional[Callable[[Any], None]] = None, on_fail: Optional[Callable[[str], None]] = None,
             on_progress: Optional[Callable[[float], None]] = None) -> Task:
    t = Task(fn)
    _ACTIVE.add(t)
    t.signals.finished.connect(lambda _r, t=t: _ACTIVE.discard(t))
    t.signals.failed.connect(lambda _m, t=t: _ACTIVE.discard(t))
    if on_done:
        t.signals.finished.connect(on_done)
    if on_fail:
        t.signals.failed.connect(on_fail)
    if on_progress:
        t.signals.progress.connect(on_progress)
    QtCore.QThreadPool.globalInstance().start(t)
    return t
