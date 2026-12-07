"""The Qt side of the scripting ``Host``: calls marshalled onto the GUI thread, the main window, and the bridge that brings a run's output
and state changes from its thread to the widgets that show them. Create these on the GUI thread."""
from __future__ import annotations

import threading
from typing import Callable, List, Optional, Tuple

from PyQt6 import QtCore, QtWidgets

from .runtime import Host, ScriptError, ScriptStopped, current_run

Qt = QtCore.Qt


class _Job:
    __slots__ = ("fn", "args", "kwargs", "done", "result", "error", "cancelled")

    def __init__(self, fn: Callable, args: tuple, kwargs: dict) -> None:
        self.fn, self.args, self.kwargs = fn, args, kwargs
        self.done = threading.Event()
        self.result = None
        self.error: Optional[BaseException] = None
        self.cancelled = False


class _Bridge(QtCore.QObject):
    call = QtCore.pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self.call.connect(self._run, Qt.ConnectionType.QueuedConnection)

    @QtCore.pyqtSlot(object)
    def _run(self, job: _Job) -> None:
        try:
            if not job.cancelled:
                job.result = job.fn(*job.args, **job.kwargs)
        except BaseException as exc:                          # (handed back to the script that asked)
            job.error = exc
        finally:
            job.done.set()


def find_window(ctx):
    """The main window of an application context, None when there is none (a context used without a window)."""
    from ..ui.main_window import MainWindow
    for w in QtWidgets.QApplication.topLevelWidgets():
        if isinstance(w, MainWindow) and w.ctx is ctx:
            return w
    return None


class QtHost(Host):
    """``call_gui`` posts the call to the GUI thread - the thread this host was created on - and waits for its result; a stop request
    ends the wait (the call is dropped if it has not started)."""

    def __init__(self, ctx, window=None) -> None:
        super().__init__(ctx, window if window is not None else (lambda: find_window(ctx)))
        self._gui_ident = threading.get_ident()
        self._bridge = _Bridge()
        self.closed = False

    def on_gui_thread(self) -> bool:
        return threading.get_ident() == self._gui_ident

    @property
    def window(self):
        """The main window, None without one. Found on the GUI thread: walking Qt's top-level widgets from a script's own thread can crash
        the application when the interface changes at the same moment (a tab being made, a card closing)."""
        if self.on_gui_thread() or not callable(self._window):
            return Host.window.fget(self)
        return self.call_gui(lambda: Host.window.fget(self))

    def close(self) -> None:
        """No call waits for the GUI thread any more (the application is closing)."""
        self.closed = True

    def call_gui(self, fn: Callable, *args, **kwargs):
        if self.on_gui_thread():
            return fn(*args, **kwargs)
        job = _Job(fn, args, kwargs)
        self._bridge.call.emit(job)
        run = current_run()
        while not job.done.wait(0.05):
            if run is not None and run.should_stop:
                job.cancelled = True
                raise ScriptStopped()
            if self.closed:
                job.cancelled = True
                raise ScriptError("the application is closing")
        if job.error is not None:
            raise job.error
        return job.result


def host_for(ctx) -> QtHost:
    """The one host of an application context (made on first use, on the GUI thread)."""
    host = getattr(ctx, "script_host", None)
    if host is None:
        host = ctx.script_host = QtHost(ctx)
    return host


class RunBridge(QtCore.QObject):
    """Brings ``ScriptRun`` callbacks (they come from the script's thread) to the GUI thread: ``output(stream, text)`` with the text of
    many ``print`` calls joined, ``state(state)``. Pass ``on_output`` / ``on_state`` to the ``ScriptRun``."""

    output = QtCore.pyqtSignal(str, str)
    state = QtCore.pyqtSignal(str)
    _wake = QtCore.pyqtSignal()
    _state = QtCore.pyqtSignal(str)

    def __init__(self, parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._chunks: List[Tuple[str, str]] = []
        self._pending = False
        self._wake.connect(self._drain, Qt.ConnectionType.QueuedConnection)
        self._state.connect(self._on_state, Qt.ConnectionType.QueuedConnection)

    def on_output(self, stream: str, text: str) -> None:
        with self._lock:
            self._chunks.append((stream, text))
            wake = not self._pending
            self._pending = True
        if wake:
            self._wake.emit()

    def on_state(self, state: str) -> None:
        self._state.emit(state)

    @QtCore.pyqtSlot()
    def _drain(self) -> None:
        with self._lock:
            chunks, self._chunks, self._pending = self._chunks, [], False
        merged: List[List[str]] = []
        for stream, text in chunks:
            if merged and merged[-1][0] == stream:
                merged[-1][1] += text
            else:
                merged.append([stream, text])
        for stream, text in merged:
            self.output.emit(stream, text)

    @QtCore.pyqtSlot(str)
    def _on_state(self, state: str) -> None:
        self._drain()                                          # (the run's last output comes before its end)
        self.state.emit(state)
