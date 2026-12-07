"""Playback controls for an opened recording: play/pause/seek/speed driving a shared playhead."""
from __future__ import annotations

import time
from typing import Optional, Tuple

from PyQt6 import QtCore, QtWidgets

from .context import AppContext

Qt = QtCore.Qt
SPEEDS = [0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 50.0, 100.0]


class PlaybackBar(QtWidgets.QFrame):
    """Hidden until a recording is opened; drives ``ctx.playhead_s`` (display seconds)."""

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.playing = False
        self._extent: Optional[Tuple[float, float]] = None
        self._last = time.perf_counter()
        self._slider_busy = False
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(6, 2, 6, 2)
        self.title = QtWidgets.QLabel("")
        lay.addWidget(self.title)
        self.btn_start = QtWidgets.QToolButton()
        self.btn_start.setText("⏮")
        self.btn_start.setToolTip("Jump to start")
        self.btn_start.clicked.connect(lambda: self.seek(self._extent[0] if self._extent else 0))
        self.btn_play = QtWidgets.QToolButton()
        self.btn_play.setText("▶")
        self.btn_play.setCheckable(True)
        self.btn_play.setToolTip("Play / pause  (Space)")
        self.btn_play.toggled.connect(self._play_toggled)
        for b in (self.btn_start, self.btn_play):
            lay.addWidget(b)
        self.speed = QtWidgets.QComboBox()
        for s in SPEEDS:
            self.speed.addItem(f"{s:g}×", s)
        self.speed.setCurrentIndex(SPEEDS.index(1.0))
        self.speed.setToolTip("Playback speed")
        lay.addWidget(self.speed)
        self.loop = QtWidgets.QCheckBox("Loop")
        lay.addWidget(self.loop)
        self.slider = QtWidgets.QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 10000)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_slider_busy", True))
        self.slider.sliderReleased.connect(lambda: setattr(self, "_slider_busy", False))
        self.slider.valueChanged.connect(self._slider_moved)
        lay.addWidget(self.slider, 1)
        self.time_lbl = QtWidgets.QLabel("0.000 / 0.000 s")
        self.time_lbl.setMinimumWidth(150)
        lay.addWidget(self.time_lbl)
        close = QtWidgets.QToolButton()
        close.setText("✕")
        close.setToolTip("Close this recording")
        close.clicked.connect(self.close_recording)
        lay.addWidget(close)
        self.setVisible(False)
        ctx.sessions_changed.connect(self._sessions_changed)

    def set_session(self, sid: Optional[str]) -> None:
        self.playing = False
        self.btn_play.blockSignals(True)
        self.btn_play.setChecked(False)
        self.btn_play.setText("▶")
        self.btn_play.blockSignals(False)
        self.ctx.playback_session = sid
        if sid is None:
            self.ctx.playhead_s = None
            self._extent = None
            self.setVisible(False)
            return
        sess = self.ctx.session(sid)
        ext = sess.time_extent() if sess else None
        if ext is None:
            self.setVisible(False)
            return
        self._extent = (self.ctx.display_s(sid, ext[0]), self.ctx.display_s(sid, ext[1]))
        self.title.setText(f"<b>▶ {sess.name}</b>")
        self.setVisible(True)
        self.seek(self._extent[0])

    def _sessions_changed(self) -> None:
        if self.ctx.playback_session and self.ctx.playback_session not in self.ctx.sessions:
            self.set_session(None)

    def close_recording(self) -> None:
        sid = self.ctx.playback_session
        if sid:
            self.set_session(None)
            self.ctx.close_session(sid)

    def seek(self, t: float) -> None:
        if self._extent is None:
            return
        t = max(self._extent[0], min(self._extent[1], t))
        self.ctx.playhead_s = t
        self.ctx.playhead_changed.emit()
        self._update_widgets()

    def _play_toggled(self, on: bool) -> None:
        self.playing = on
        self.btn_play.setText("⏸" if on else "▶")
        self._last = time.perf_counter()
        if on and self._extent and self.ctx.playhead_s is not None and self.ctx.playhead_s >= self._extent[1] - 1e-6:
            self.seek(self._extent[0])

    def toggle(self) -> None:
        if self.isVisible():
            self.btn_play.setChecked(not self.btn_play.isChecked())

    def _slider_moved(self, v: int) -> None:
        if self._extent is None:      # programmatic updates block signals, so any change here is user input
            return
        a, b = self._extent
        self.seek(a + (b - a) * v / 10000.0)

    def tick(self) -> None:
        now = time.perf_counter()
        dt = now - self._last
        self._last = now
        if not self.isVisible() or self._extent is None or self.ctx.playhead_s is None:
            return
        if self.playing:
            t = self.ctx.playhead_s + dt * float(self.speed.currentData())
            if t >= self._extent[1]:
                if self.loop.isChecked():
                    t = self._extent[0]
                else:
                    t = self._extent[1]
                    self.btn_play.setChecked(False)
            self.ctx.playhead_s = t
            self.ctx.playhead_changed.emit()
        self._update_widgets()

    def _update_widgets(self) -> None:
        if self._extent is None or self.ctx.playhead_s is None:
            return
        a, b = self._extent
        t = self.ctx.playhead_s
        if not self._slider_busy:
            self.slider.blockSignals(True)
            self.slider.setValue(int(10000 * (t - a) / max(b - a, 1e-9)))
            self.slider.blockSignals(False)
        self.time_lbl.setText(f"{t - a:.3f} / {b - a:.3f} s")
