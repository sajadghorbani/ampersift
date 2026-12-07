"""The Qt side of the browser view: compose what the application looks like, and replay the browser's input into it.

Everything here runs on the GUI thread (a QTimer produces frames, another drains the input queue); the HTTP threads only
touch the thread-safe ``FrameHub`` and the input queue.

Composition: the main window plus every other visible top-level widget (dialogs, menus, combo-box lists, tool tips), drawn
at its screen position on one canvas, so a popup that sticks out of the window is still seen. ``origin`` is the canvas'
top-left in screen coordinates; the browser sends pixel positions on the canvas, which map back to screen positions.
"""
from __future__ import annotations

import collections
import queue
import threading
import time
import zlib
from typing import List, Optional, Tuple

from PyQt6 import QtCore, QtGui, QtTest, QtWidgets

from ..ui import theme

Qt = QtCore.Qt
MAX_CANVAS = 4096
KEEPALIVE_S = 2.0

KEYS = {
    "Enter": Qt.Key.Key_Return, "Escape": Qt.Key.Key_Escape, "Tab": Qt.Key.Key_Tab, "Backspace": Qt.Key.Key_Backspace,
    "Delete": Qt.Key.Key_Delete, "Insert": Qt.Key.Key_Insert, "Home": Qt.Key.Key_Home, "End": Qt.Key.Key_End,
    "PageUp": Qt.Key.Key_PageUp, "PageDown": Qt.Key.Key_PageDown, "ArrowLeft": Qt.Key.Key_Left, "ArrowRight": Qt.Key.Key_Right,
    "ArrowUp": Qt.Key.Key_Up, "ArrowDown": Qt.Key.Key_Down, " ": Qt.Key.Key_Space, "ContextMenu": Qt.Key.Key_Menu,
}
KEYS.update({f"F{i}": getattr(Qt.Key, f"Key_F{i}") for i in range(1, 13)})
BUTTONS = {0: Qt.MouseButton.LeftButton, 1: Qt.MouseButton.MiddleButton, 2: Qt.MouseButton.RightButton}


class FrameHub:
    """Latest encoded frame, shared with the HTTP threads."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self.seq = 0
        self.jpeg: bytes = b""
        self.size: Tuple[int, int] = (0, 0)
        self.viewers = 0
        self._want = False                       # someone asked for a fresh picture although nobody is streaming

    def publish(self, jpeg: bytes, size: Tuple[int, int]) -> None:
        with self._cv:
            self.seq += 1
            self.jpeg, self.size = jpeg, size
            self._cv.notify_all()

    def wait_next(self, last_seq: int, timeout: float) -> Optional[Tuple[int, bytes]]:
        with self._cv:
            if self.seq == last_seq:
                self._cv.wait(timeout)
            if self.seq == last_seq:
                return None
            return self.seq, self.jpeg

    def request(self) -> None:
        """Ask the GUI thread for a new frame now (used by single-frame requests and when a viewer connects)."""
        self._want = True

    def take_request(self) -> bool:
        want, self._want = self._want, False
        return want

    def fresh(self, timeout: float = 2.5) -> Tuple[int, bytes]:
        """A frame newer than the moment of the call (or the last one after ``timeout``)."""
        seq = self.seq
        self.request()
        nxt = self.wait_next(seq, timeout)
        return nxt if nxt is not None else (self.seq, self.jpeg)

    def enter(self) -> None:
        with self._cv:
            self.viewers += 1
        self._want = True

    def leave(self) -> None:
        with self._cv:
            self.viewers = max(0, self.viewers - 1)

    def wake_all(self) -> None:
        with self._cv:
            self._cv.notify_all()


def validate_events(raw) -> Optional[List[dict]]:
    """Sanitise a list of browser events (called on the HTTP thread). None = malformed."""
    if not isinstance(raw, list) or len(raw) > 256:
        return None
    out = []
    for e in raw:
        if not isinstance(e, dict):
            return None
        t = e.get("t")
        if t not in ("move", "down", "up", "dbl", "wheel", "key", "text", "leave"):
            return None
        ev: dict = {"t": t}
        for k in ("x", "y", "dx", "dy"):
            v = e.get(k, 0)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v != v or abs(v) > 1e6:
                return None
            ev[k] = int(v)
        b = e.get("b", 0)
        ev["b"] = b if b in (0, 1, 2) else 0
        for k in ("ctrl", "shift", "alt", "meta"):
            ev[k] = bool(e.get(k, False))
        key = e.get("key", "")
        text = e.get("text", "")
        if not isinstance(key, str) or not isinstance(text, str) or len(key) > 32 or len(text) > 256:
            return None
        ev["key"], ev["text"] = key, text
        out.append(ev)
    return out


class ScreenSource(QtCore.QObject):
    def __init__(self, window: QtWidgets.QWidget, hub: FrameHub, fps: float = 8.0, quality: int = 80,
                 interactive: bool = True) -> None:
        super().__init__(window)
        self.window = window
        self.hub = hub
        self.interactive = interactive
        self.quality = int(max(30, min(95, quality)))
        self.origin = QtCore.QPoint(0, 0)
        self._inbox: "queue.Queue[dict]" = queue.Queue()
        self._pending: "collections.deque[dict]" = collections.deque()
        self._crc: Optional[int] = None
        self._last_pub = 0.0
        self._pressed: Optional[QtWidgets.QWidget] = None
        self.frames = 0
        self.errors: List[str] = []
        self._frame_timer = QtCore.QTimer(self)
        self._frame_timer.setInterval(max(20, int(1000.0 / max(0.5, float(fps)))))
        self._frame_timer.timeout.connect(self._tick)
        self._input_timer = QtCore.QTimer(self)
        self._input_timer.setInterval(8)
        self._input_timer.timeout.connect(self._drain)

    def start(self) -> None:
        self._frame_timer.start()
        self._input_timer.start()
        self._tick(force=True)

    def stop(self) -> None:
        self._frame_timer.stop()
        self._input_timer.stop()

    # ------------------------------------------------------------------------------------------ frames
    def _visible_tops(self) -> List[QtWidgets.QWidget]:
        main = self.window
        others = []
        for w in QtWidgets.QApplication.topLevelWidgets():
            if w is main or not w.isVisible() or w.isMinimized() or w.width() < 2 or w.height() < 2:
                continue
            others.append(w)
        popup_types = (Qt.WindowType.Popup, Qt.WindowType.ToolTip)

        def rank(w):
            return (1 if (w.windowType() in popup_types or isinstance(w, QtWidgets.QMenu)) else 0,
                    1 if (w.isModal() or isinstance(w, QtWidgets.QDialog)) else 0)
        others.sort(key=lambda w: (rank(w)[1], rank(w)[0]))        # dialogs above the window, popups above dialogs
        return [main] + others

    def compose(self) -> QtGui.QImage:
        tops = self._visible_tops()
        rects = [QtCore.QRect(w.mapToGlobal(QtCore.QPoint(0, 0)), w.size()) for w in tops]
        union = rects[0]
        for r in rects[1:]:
            union = union.united(r)
        union = union.intersected(QtCore.QRect(union.topLeft(), QtCore.QSize(MAX_CANVAS, MAX_CANVAS)))
        self.origin = union.topLeft()
        canvas = QtGui.QImage(union.size(), QtGui.QImage.Format.Format_RGB32)
        canvas.fill(QtGui.QColor(theme.BG))
        p = QtGui.QPainter(canvas)
        for w, r in zip(tops, rects):
            p.drawPixmap(r.topLeft() - union.topLeft(), w.grab())
        p.end()
        return canvas

    def _tick(self, force: bool = False) -> None:
        asked = self.hub.take_request()
        if not force and self.hub.viewers == 0 and not asked:
            return
        try:
            img = self.compose()
            bits = img.constBits()
            bits.setsize(img.sizeInBytes())
            crc = zlib.crc32(bytes(bits))
            now = time.monotonic()
            if not force and not asked and crc == self._crc and now - self._last_pub < KEEPALIVE_S:
                return
            buf = QtCore.QBuffer()
            buf.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
            img.save(buf, "JPEG", self.quality)
            self.hub.publish(bytes(buf.data()), (img.width(), img.height()))
            self._crc, self._last_pub = crc, now
            self.frames += 1
        except Exception as exc:                                  # a broken frame must never disturb the application
            self.errors.append(f"frame: {exc!r}")
            del self.errors[:-20]

    # ------------------------------------------------------------------------------------------ input
    def push_events(self, events: List[dict]) -> bool:
        if not self.interactive:
            return False
        for e in events:
            self._inbox.put(e)
        return True

    def _drain(self) -> None:
        """Move the browser's events from the thread-safe inbox to ``_pending`` (consecutive moves collapse to the latest)."""
        try:
            while True:
                e = self._inbox.get_nowait()
                if self._pending and e["t"] == "move" and self._pending[-1]["t"] == "move":
                    self._pending[-1] = e
                else:
                    self._pending.append(e)
        except queue.Empty:
            pass
        if self._pending:
            QtCore.QTimer.singleShot(0, self._pump)

    def _pump(self) -> None:
        """Handle one pending event. Handling may open a menu or dialog with its own blocking event loop, and Qt does not
        fire a timer again while its handler is running; so each event gets a fresh single-shot timer and the events that
        follow are delivered from inside that nested loop, in order."""
        if not self._pending:
            return
        e = self._pending.popleft()
        if self._pending:
            QtCore.QTimer.singleShot(0, self._pump)
        try:
            self._handle(e)
        except Exception as exc:
            self.errors.append(f"input {e.get('t')}: {exc!r}")
            del self.errors[:-20]
        QtCore.QTimer.singleShot(30, lambda: self._tick())         # show the effect soon after the input

    @staticmethod
    def _mods(e: dict) -> Qt.KeyboardModifier:
        m = Qt.KeyboardModifier.NoModifier
        if e.get("ctrl"):
            m |= Qt.KeyboardModifier.ControlModifier
        if e.get("shift"):
            m |= Qt.KeyboardModifier.ShiftModifier
        if e.get("alt"):
            m |= Qt.KeyboardModifier.AltModifier
        if e.get("meta"):
            m |= Qt.KeyboardModifier.MetaModifier
        return m

    def _target(self, g: QtCore.QPoint) -> Optional[QtWidgets.QWidget]:
        app = QtWidgets.QApplication
        popup = app.activePopupWidget()
        if popup is not None:
            if popup.geometry().contains(g):
                return popup.childAt(popup.mapFromGlobal(g)) or popup
            popup.close()                                         # a click outside closes the open menu, as a real one does
            return None
        w = app.widgetAt(g)
        modal = app.activeModalWidget()
        if modal is not None and (w is None or w.window() is not modal):
            return None                                           # a modal dialog blocks the rest of the window
        if w is None:
            local = self.window.mapFromGlobal(g)
            if self.window.rect().contains(local):
                w = self.window.childAt(local) or self.window
        return w

    def _handle(self, e: dict) -> None:
        t = e["t"]
        mods = self._mods(e)
        if t in ("key", "text"):
            self._key(e, mods)
            return
        g = self.origin + QtCore.QPoint(e["x"], e["y"])
        btn = BUTTONS[e["b"]]
        if t in ("move", "up") and self._pressed is not None:     # a drag stays with the widget that received the press
            w = self._pressed
        else:
            w = self._target(g)
        if w is None:
            if t == "up":
                self._pressed = None
            return
        local = w.mapFromGlobal(g)
        if t == "move":
            QtTest.QTest.mouseMove(w, local)
        elif t == "down":
            self._pressed = w
            QtTest.QTest.mousePress(w, btn, mods, local)
        elif t == "up":
            self._pressed = None                                  # (before the release: it may open a menu that blocks until closed)
            QtTest.QTest.mouseRelease(w, btn, mods, local)
        elif t == "dbl":
            QtTest.QTest.mouseDClick(w, btn, mods, local)
        elif t == "wheel":
            ev = QtGui.QWheelEvent(QtCore.QPointF(local), QtCore.QPointF(g), QtCore.QPoint(0, 0),
                                   QtCore.QPoint(-e["dx"], -e["dy"]), Qt.MouseButton.NoButton, mods,
                                   Qt.ScrollPhase.NoScrollPhase, False)
            QtWidgets.QApplication.sendEvent(w, ev)

    def _key(self, e: dict, mods: Qt.KeyboardModifier) -> None:
        app = QtWidgets.QApplication
        w = app.focusWidget() or app.activePopupWidget() or app.activeWindow() or self.window
        if e["t"] == "text":
            if e["text"]:
                QtTest.QTest.keyClicks(w, e["text"])
            return
        key = e["key"]
        if key in KEYS:
            QtTest.QTest.keyClick(w, KEYS[key], mods)
        elif len(key) == 1:
            QtTest.QTest.keyClick(w, key, mods)
