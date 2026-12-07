"""Current histogram (heatmap): distribution of current over time for one device."""
from __future__ import annotations

import math
import time
from typing import Dict, List, Optional

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis.histogram import Histogram, current_histogram
from ..axes import CurrentAxis
from ..chartkit import StatRow, fill_device_menu, power_window_text
from ..context import AppContext, SourceRef
from ..theme import TEXT, TEXT_DIM
from ..workers import run_task
from .timebase import TimeAxisPanel

Qt = QtCore.Qt
C_MIN, C_MAX = -1.0, 2.0          # log10(percent): 0.1 % .. 100 %


def build_lut() -> np.ndarray:
    """Navy → blue → cyan → green → yellow → orange → red."""
    stops = [(0.00, (8, 16, 70)), (0.18, (10, 40, 200)), (0.36, (0, 150, 255)), (0.50, (0, 230, 200)),
             (0.62, (60, 235, 90)), (0.76, (255, 235, 40)), (0.88, (255, 140, 20)), (1.00, (230, 25, 25))]
    xs = np.linspace(0, 1, 256)
    lut = np.zeros((256, 4), dtype=np.uint8)
    pos = [s[0] for s in stops]
    for ch in range(3):
        lut[:, ch] = np.interp(xs, pos, [s[1][ch] for s in stops])
    lut[:, 3] = 255
    return lut


LUT = build_lut()


class ColorBar(QtWidgets.QWidget):
    """Vertical colour scale labelled 0.1 … 100 (percent of a column's samples, log scale)."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedWidth(64)

    def paintEvent(self, _e) -> None:
        p = QtGui.QPainter(self)
        h = self.height()
        top, bot = 14, h - 38
        x, w = 8, 14
        grad = QtGui.QLinearGradient(0, bot, 0, top)
        for i in range(0, 256, 16):
            c = LUT[i]
            grad.setColorAt(i / 255.0, QtGui.QColor(int(c[0]), int(c[1]), int(c[2])))
        p.fillRect(QtCore.QRect(x, top, w, bot - top), grad)
        p.setPen(QtGui.QColor(TEXT_DIM))
        p.drawRect(QtCore.QRect(x, top, w, bot - top))
        p.setPen(QtGui.QColor(TEXT))
        for val, label in ((2.0, "100"), (1.0, "10"), (0.0, "1"), (-1.0, "0.1")):
            y = bot - (val - C_MIN) / (C_MAX - C_MIN) * (bot - top)
            p.drawLine(x + w, int(y), x + w + 4, int(y))
            p.drawText(x + w + 7, int(y) + 4, label)
        p.setPen(QtGui.QColor(TEXT_DIM))
        f = p.font()
        f.setPointSizeF(7.5)
        p.setFont(f)
        p.drawText(QtCore.QRect(0, bot + 6, self.width(), 30), Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextWordWrap,
                   "% of\nsamples")


class HistogramPanel(TimeAxisPanel):
    panel_type = "histogram"
    default_title = "Current Histogram (Heatmap)"
    has_header = True

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id, y_axis_class=CurrentAxis)
        self.axis_cur = self.axis_y
        self.ref: Optional[SourceRef] = None
        self.log_y = False
        self.n_bins = 96
        self.hist: Optional[Histogram] = None
        self._busy = False
        self._last_start = 0.0
        self._gen = 0
        self.img = pg.ImageItem(axisOrder="col-major")
        self.img.setZValue(1)
        self.plot.addItem(self.img)
        self.colorbar = ColorBar()
        self.body.addWidget(self.colorbar)
        self.note = QtWidgets.QLabel("")
        self.note.setProperty("dim", True)
        self.note.setContentsMargins(8, 0, 8, 2)
        self._root.addWidget(self.note)
        self.act_log = self.add_toggle("Log", "Logarithmic current axis", False, self._log_toggled)
        self.header.setVisible(False)
        self.vb.setLimits(yMin=-1e9)
        ctx.sources_changed.connect(self._pick_default)
        ctx.sessions_changed.connect(self._pick_default)
        self._pick_default()

    # ----------------------------------------------------------------------- device
    def _refs(self) -> List[SourceRef]:
        return self.ctx.all_power_refs()

    def _pick_default(self) -> None:
        refs = self._refs()
        if self.ref not in refs:
            self.ref = refs[0] if refs else None
            self._last_sig = None
        self._retitle()

    def _retitle(self) -> None:
        self.auto_title("Histogram", self.ctx.source_name(self.ref) if self.ref else "")

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu chooses which device's current distribution is shown."""
        self._device_menu(menu.addMenu("Device"))

    def _device_menu(self, menu: QtWidgets.QMenu) -> None:
        fill_device_menu(menu, self._refs(), self.ref, self.ctx.source_name, self.set_device, "(no power sources yet)")

    def selection_stat_rows(self, a: float, b: float) -> List[StatRow]:
        stream = self.ctx.stream(self.ref) if self.ref else None
        sess = self.ctx.session(self.ref[0]) if self.ref else None
        if stream is None or sess is None:
            return []
        off = sess.time_offset_ns
        return [(self.ctx.source_name(self.ref), self.ctx.source_color(self.ref),
                 power_window_text(stream.stats(a * 1e9 - off, b * 1e9 - off)))]

    def set_device(self, ref: SourceRef) -> None:
        self.ref = ref
        self._retitle()
        self._last_sig = None
        self._dirty = True

    def _log_toggled(self, on: bool) -> None:
        self.log_y = on
        self.axis_cur.log_mode = on
        self._last_sig = None
        self._dirty = True

    def on_sessions_changed(self) -> None:
        self._pick_default()

    # ------------------------------------------------------------------- hooks
    def session_ids(self) -> List[str]:
        return [self.ref[0]] if self.ref else ["live"]

    def data_version(self) -> tuple:
        st = self.ctx.stream(self.ref) if self.ref else None
        return (self.ref, st.version // 25 if st else 0, self.log_y)

    def redraw(self, x0: float, x1: float) -> None:
        if self.ref is None:
            return
        now = time.time()
        if self._busy or now - self._last_start < 0.4:
            self._dirty = True                       # try again on a later tick
            return
        stream = self.ctx.stream(self.ref)
        if stream is None:
            return
        off = self.ctx.session(self.ref[0]).time_offset_ns
        t0, t1 = x0 * 1e9 - off, x1 * 1e9 - off
        width = max(60, min(400, int(self.vb.width() / 3)))
        self._busy = True
        self._last_start = now
        self._gen += 1
        gen, log, n_bins, ref = self._gen, self.log_y, self.n_bins, self.ref

        def work(cancel, prog):
            return current_histogram(stream, t0, t1, n_cols=width, n_bins=n_bins, log=log)

        def done(h):
            self._busy = False
            if gen == self._gen and ref == self.ref:
                self._apply(h, off)

        def fail(msg):
            self._busy = False
            self.note.setText(f"Histogram failed: {msg}")

        run_task(work, on_done=done, on_fail=fail)

    def _apply(self, h: Optional[Histogram], off_ns: float) -> None:
        self.hist = h
        if h is None:
            self.img.clear()
            self.note.setText("")
            return
        with np.errstate(divide="ignore"):
            v = np.log10(np.maximum(h.percent, 1e-9))
        idx = np.clip((v - C_MIN) / (C_MAX - C_MIN) * 255.0, 0, 255).astype(np.uint8)
        rgba = LUT[idx]
        rgba[h.percent <= 0] = (9, 16, 34, 255)                         # no samples: card background
        self.img.setImage(rgba, autoLevels=False)
        ylo, yhi = (math.log10(h.y_edges[0]), math.log10(h.y_edges[-1])) if h.log else (h.y_edges[0], h.y_edges[-1])
        t0, t1 = (h.t_edges_ns[0] + off_ns) / 1e9, (h.t_edges_ns[-1] + off_ns) / 1e9
        self.img.setRect(QtCore.QRectF(t0, ylo, t1 - t0, yhi - ylo))
        self.vb.setYRange(float(ylo), float(yhi), padding=0)
        self.note.setText(f"{h.n_samples:,} samples · {h.source}" + ("" if h.exact else " (approximate: block means + maxima)"))

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(log=self.log_y, device=list(self.ref) if self.ref else None)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.act_log.setChecked(bool(cfg.get("log", False)))
        d = cfg.get("device")
        if d and tuple(d) in self._refs():
            self.ref = tuple(d)
        self._retitle()

    def cleanup(self) -> None:
        super().cleanup()
        self._gen += 1
        for sig, slot in ((self.ctx.sources_changed, self._pick_default), (self.ctx.sessions_changed, self._pick_default)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
