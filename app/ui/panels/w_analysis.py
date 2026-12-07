"""Analysis widgets: an FFT / frequency spectrum, a spectrogram, a waterfall plot, a value histogram, peak detection and signal
statistics of the chosen channels.

The spectra are computed from the last readings of the channel on an even time grid (a PPK2 from its raw samples at the sample
rate; an instrument or a UART field interpolated onto the points of the window), with the window function and size of the menu.
"""
from __future__ import annotations

import math
from collections import deque
from typing import Deque, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ..channels import ChannelData, si_split
from ..theme import PANEL, TEXT, qcolor
from .series_chart import SeriesAxis
from .w_base import ChannelPanel, channel_color
from .w_plots import PlotHost, YFit, finite_range, new_plot, set_axis_label

Qt = QtCore.Qt
WINDOWS_FN = (("hann", "Hann"), ("hamming", "Hamming"), ("blackman", "Blackman"), ("rect", "Rectangular"))
FFT_SIZES = (256, 512, 1024, 2048, 4096, 8192, 16384, 32768)


def window_fn(name: str, n: int) -> np.ndarray:
    return {"hann": np.hanning, "hamming": np.hamming, "blackman": np.blackman}.get(name, np.ones)(n)


def spectrum(x: np.ndarray, rate: float, window: str = "hann", remove_dc: bool = True) -> Tuple[np.ndarray, np.ndarray]:
    """``(frequency Hz, amplitude)`` of the one-sided spectrum of ``x`` (amplitude in the unit of ``x``: a sine of amplitude A reads A)."""
    n = len(x)
    if n < 4 or rate <= 0:
        return np.empty(0), np.empty(0)
    x = np.asarray(x, dtype=np.float64)
    if remove_dc:
        x = x - x.mean()
    w = window_fn(window, n)
    mag = np.abs(np.fft.rfft(x * w)) * 2.0 / max(w.sum(), 1e-30)
    mag[0] /= 2.0
    return np.fft.rfftfreq(n, 1.0 / rate), mag


def to_db(mag: np.ndarray, floor: float = 1e-12) -> np.ndarray:
    return 20.0 * np.log10(np.maximum(mag, floor))


def find_peaks_np(t: np.ndarray, v: np.ndarray, threshold: float, min_gap_s: float) -> List[int]:
    """Indices of the local maxima above ``threshold``, the highest first kept when two are closer than ``min_gap_s``."""
    if len(v) < 3:
        return []
    ok = np.isfinite(v)
    vv = np.where(ok, v, -np.inf)
    cand = np.nonzero((vv[1:-1] > vv[:-2]) & (vv[1:-1] >= vv[2:]) & (vv[1:-1] > threshold))[0] + 1
    keep: List[int] = []
    for i in cand[np.argsort(-vv[cand])]:
        if all(abs(t[i] - t[j]) >= min_gap_s for j in keep):
            keep.append(int(i))
    return sorted(keep)


def _menu_radio(menu: QtWidgets.QMenu, title: str, choices, current, setter) -> None:
    sub = menu.addMenu(title)
    for key, label in choices:
        a = sub.addAction(label)
        a.setCheckable(True)
        a.setChecked(current == key)
        a.triggered.connect(lambda _=False, k=key: setter(k))


# ================================================================================================================== FFT
class FftPanel(ChannelPanel):
    """The frequency spectrum of one channel (amplitude against frequency), with the strongest peak named."""
    panel_type = "w_fft"
    default_title = "FFT Spectrum"
    refresh_div = 6
    single = True
    default_window = 10.0
    default_options = {"size": 4096, "window": "hann", "db": True, "logx": False, "dc": True, "peak": True, "average": 1}

    def build(self) -> QtWidgets.QWidget:
        self.plot = new_plot(unit_bottom=True)
        self.axis_x: SeriesAxis = self.plot.getAxis("bottom")
        self.axis_x.set_unit("Hz")
        self.curve = pg.PlotCurveItem(pen=pg.mkPen("#2f7bff", width=1.4), fillLevel=None, connect="finite")
        self.plot.addItem(self.curve)
        self.peak_dot = pg.ScatterPlotItem(size=9, pen=pg.mkPen("#ffffff", width=1.2), brush=pg.mkBrush("#ff9a1f"))
        self.peak_txt = pg.TextItem(anchor=(0.5, 1.2), color="#ff9a1f")
        self.peak_txt.setFont(QtGui.QFont("Segoe UI", 9, QtGui.QFont.Weight.DemiBold))
        for it in (self.peak_dot, self.peak_txt):
            self.plot.addItem(it, ignoreBounds=True)
        self._acc: Optional[np.ndarray] = None
        self._acc_n = 0
        self.yfit = YFit()
        return self.plot

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        _menu_radio(menu, "FFT size", [(n, str(n)) for n in FFT_SIZES], int(self.options.get("size", 4096)),
                    lambda k: self.set_option("size", k))
        _menu_radio(menu, "Window function", WINDOWS_FN, self.options.get("window", "hann"), lambda k: self.set_option("window", k))
        _menu_radio(menu, "Averaging", [(1, "None"), (4, "4 spectra"), (16, "16 spectra")], int(self.options.get("average", 1)),
                    lambda k: self.set_option("average", k))
        for key, label in (("db", "Amplitude in dB"), ("logx", "Logarithmic frequency"), ("dc", "Remove the DC part"),
                           ("peak", "Name the strongest peak")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(bool(self.options.get(key)))
            a.toggled.connect(lambda on, k=key: self.set_option(k, bool(on)))

    def options_changed(self) -> None:
        self._acc, self._acc_n = None, 0
        self.yfit.reset()
        super().options_changed()

    def update_view(self, chans: List[ChannelData]) -> None:
        c = chans[0]
        opt = self.options
        x, rate = c.uniform(int(opt.get("size", 4096)), self.window_s)
        f, mag = spectrum(x, rate, str(opt.get("window", "hann")), bool(opt.get("dc", True)))
        if not len(f):
            self.curve.setData([], [])
            return
        avg = int(opt.get("average", 1))
        if avg > 1:
            if self._acc is None or len(self._acc) != len(mag):
                self._acc, self._acc_n = mag.copy(), 1
            else:
                self._acc_n = min(self._acc_n + 1, avg)
                self._acc += (mag - self._acc) / self._acc_n
            mag = self._acc
        db = bool(opt.get("db", True))
        y = to_db(mag) if db else mag
        fx, y = f[1:], y[1:]                                       # (no DC bin: it is the mean, or zero)
        logx = bool(opt.get("logx"))
        self.plot.setLogMode(x=logx, y=False)
        self.curve.setData(np.log10(fx) if logx else fx, y)
        self.axis_x.set_unit("Hz")
        self.plot.getAxis("left").set_unit("" if db else c.unit)
        set_axis_label(self.plot, "left", f"dB re 1 {c.unit}".strip() if db else f"amplitude {c.unit}".strip())
        set_axis_label(self.plot, "bottom", f"frequency - {c.label}")
        if opt.get("peak", True) and len(y):
            k = int(np.argmax(y))
            px = math.log10(fx[k]) if logx else fx[k]
            n, u = si_split(fx[k], "Hz")
            self.peak_dot.setData([px], [y[k]])
            self.peak_txt.setText(f"{n} {u}")
            self.peak_txt.setPos(px, y[k])
            self.peak_dot.setVisible(True)
            self.peak_txt.setVisible(True)
        else:
            self.peak_dot.setVisible(False)
            self.peak_txt.setVisible(False)
        lo, hi = float(np.min(y)), float(np.max(y))
        if db:
            lo = max(lo, hi - 120.0)
        self.plot.setXRange(float(self.curve.xData[0]), float(self.curve.xData[-1]), padding=0.01)
        self.yfit.fit(self.plot, lo, hi, pad=0.06)


# ================================================================================================ spectrogram, waterfall
class _SpectrumHistory(ChannelPanel):
    """A channel's spectrum every refresh, kept for the last few hundred refreshes (spectrogram and waterfall)."""
    single = True
    refresh_div = 6
    default_window = 5.0
    ROWS = 120
    default_options = {"size": 512, "window": "hann"}

    def _init_history(self) -> None:
        self._rows: Deque[np.ndarray] = deque(maxlen=self.ROWS)
        self._freq: Optional[np.ndarray] = None

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        _menu_radio(menu, "FFT size", [(n, str(n)) for n in (128, 256, 512, 1024, 2048, 4096)], int(self.options.get("size", 512)),
                    lambda k: self.set_option("size", k))
        _menu_radio(menu, "Window function", WINDOWS_FN, self.options.get("window", "hann"), lambda k: self.set_option("window", k))
        menu.addAction("Clear", self.clear_history)

    def clear_history(self) -> None:
        self._rows.clear()
        self._freq = None
        self.update_now()

    def options_changed(self) -> None:
        self._rows.clear()
        self._freq = None
        super().options_changed()

    def push(self, c: ChannelData) -> bool:
        x, rate = c.uniform(int(self.options.get("size", 512)), self.window_s)
        f, mag = spectrum(x, rate, str(self.options.get("window", "hann")), True)
        if not len(f):
            return False
        f, mag = f[1:], mag[1:]
        if self._freq is None or len(f) != len(self._freq) or abs(f[-1] - self._freq[-1]) > 1e-6 * max(1.0, f[-1]):
            self._rows.clear()
            self._freq = f
        self._rows.append(to_db(mag))
        return True


class SpectrogramPanel(_SpectrumHistory):
    panel_type = "w_spectrogram"
    default_title = "Spectrogram"

    def build(self) -> QtWidgets.QWidget:
        self._init_history()
        self.plot = new_plot(left_axis=False, unit_bottom=True)
        self.plot.showGrid(False, False)
        self.plot.getAxis("bottom").set_unit("Hz")
        self.plot.setLabel("left", "time (newest at the bottom)")
        self.img = pg.ImageItem(axisOrder="row-major")
        self.img.setLookupTable(pg.colormap.get("inferno").getLookupTable(nPts=256))
        self.plot.addItem(self.img)
        return self.plot

    def update_view(self, chans: List[ChannelData]) -> None:
        if not self.push(chans[0]) and self._freq is None:
            return
        m = np.vstack(list(self._rows))
        hi = float(np.max(m))
        lo = max(float(np.min(m)), hi - 90.0)
        self.img.setImage(m, levels=(lo, hi), autoLevels=False)
        f0, f1 = float(self._freq[0]), float(self._freq[-1])
        n = len(m)
        self.img.setRect(QtCore.QRectF(f0, float(self.ROWS - n), f1 - f0, float(n)))         # (it fills up from the bottom)
        self.plot.setXRange(f0, f1, padding=0)
        self.plot.setYRange(0.0, float(self.ROWS), padding=0)
        self.plot.invertY(True)
        set_axis_label(self.plot, "bottom", f"frequency - {chans[0].label}")


class WaterfallPanel(_SpectrumHistory):
    panel_type = "w_waterfall"
    default_title = "Waterfall Plot"
    ROWS = 28

    def build(self) -> QtWidgets.QWidget:
        self._init_history()
        self.plot = new_plot(left_axis=False, unit_bottom=True)
        self.plot.getAxis("bottom").set_unit("Hz")
        self.plot.setLabel("left", "level (older spectra further back)")
        self._curves: List[pg.PlotCurveItem] = []
        return self.plot

    def update_view(self, chans: List[ChannelData]) -> None:
        if not self.push(chans[0]) and self._freq is None:
            return
        rows = list(self._rows)
        n = len(rows)
        allv = np.concatenate(rows)
        hi = float(allv.max())
        lo = max(float(allv.min()), hi - 90.0)
        span = max(hi - lo, 1.0)
        while len(self._curves) < self.ROWS:
            cu = pg.PlotCurveItem()
            self.plot.addItem(cu, ignoreBounds=True)
            self._curves.append(cu)
        f = self._freq
        x_shift = (f[-1] - f[0]) * 0.012
        for k, cu in enumerate(self._curves):
            if k >= n:
                cu.setData([], [])
                continue
            age = n - 1 - k                                           # 0: the newest, drawn in front
            row = rows[k]
            cu.setData(f - age * x_shift, (row - lo) / span + age * 0.13)
            cu.setPen(pg.mkPen(qcolor("#2f7bff", int(255 - 200 * age / max(1, self.ROWS))), width=1.3))
            cu.setBrush(pg.mkBrush(qcolor(PANEL, 255)))
            cu.setFillLevel(age * 0.13)
            cu.setZValue(100 - age)
        self.plot.setXRange(float(f[0]) - n * x_shift, float(f[-1]), padding=0.01)
        self.plot.setYRange(-0.05, 1.1 + n * 0.13, padding=0)
        set_axis_label(self.plot, "bottom", f"frequency - {chans[0].label}")


# ============================================================================================================ histogram
class ValueHistogramPanel(ChannelPanel):
    """How often each value occurred in the window, per channel (bars), with the mean and the spread marked."""
    panel_type = "w_hist"
    default_title = "Value Histogram"
    default_count = 1
    refresh_div = 8
    default_window = 30.0
    default_options = {"bins": 30, "mean": True, "normal": False}

    def build(self) -> QtWidgets.QWidget:
        self.plot = new_plot(unit_bottom=True)
        self.axis_x: SeriesAxis = self.plot.getAxis("bottom")
        self.host = PlotHost(self.plot)
        self._bars: List[pg.PlotCurveItem] = []
        self._lines: List[pg.InfiniteLine] = []
        self._normal: List[pg.PlotCurveItem] = []
        return self.host

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        _menu_radio(menu, "Bins", [(n, str(n)) for n in (10, 20, 30, 50, 100)], int(self.options.get("bins", 30)),
                    lambda k: self.set_option("bins", k))
        for key, label in (("mean", "Mark the mean and ± 1 σ"), ("normal", "Normal curve of the same mean and σ")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(bool(self.options.get(key)))
            a.toggled.connect(lambda on, k=key: self.set_option(k, bool(on)))

    def _grow(self, n: int) -> None:
        for lst, make in ((self._bars, pg.PlotCurveItem), (self._normal, pg.PlotCurveItem)):
            while len(lst) < n:
                it = make()
                self.plot.addItem(it, ignoreBounds=True)
                lst.append(it)
            while len(lst) > n:
                self.plot.removeItem(lst.pop())
        while len(self._lines) > 3 * n:
            self.plot.removeItem(self._lines.pop())
        while len(self._lines) < 3 * n:
            ln = pg.InfiniteLine(angle=90, movable=False)
            self.plot.addItem(ln, ignoreBounds=True)
            self._lines.append(ln)

    def update_view(self, chans: List[ChannelData]) -> None:
        chans = [c for c in chans if c.unit == chans[0].unit]                   # (one axis: only the channels of the first one's unit)
        self._grow(len(chans))
        data = []
        for c in chans:
            _t, v = c.values(self.window_s, 4000)
            data.append(v[np.isfinite(v)] if len(v) else v)
        lo, hi = finite_range(data)
        if not math.isfinite(lo):
            return
        if hi <= lo:
            d = abs(hi) * 0.05 or 1.0
            lo, hi = lo - d, hi + d
        bins = int(self.options.get("bins", 30))
        edges = np.linspace(lo, hi, bins + 1)
        top = 1.0
        legend = []
        for i, (c, v) in enumerate(zip(chans, data)):
            color = channel_color(i)
            legend.append((c.label, color))
            counts, _ = np.histogram(v, bins=edges) if len(v) else (np.zeros(bins), None)
            top = max(top, float(counts.max()))
            bar = self._bars[i]
            bar.setData(edges, counts.astype(float), stepMode="center")
            bar.setPen(pg.mkPen(color, width=1.2))
            bar.setBrush(pg.mkBrush(qcolor(color, 90)))
            bar.setFillLevel(0.0)
            mean, std = (float(v.mean()), float(v.std())) if len(v) else (math.nan, math.nan)
            for k, (pos, style, a) in enumerate(((mean, Qt.PenStyle.SolidLine, 230), (mean - std, Qt.PenStyle.DashLine, 150),
                                                 (mean + std, Qt.PenStyle.DashLine, 150))):
                ln = self._lines[3 * i + k]
                ln.setVisible(bool(self.options.get("mean")) and math.isfinite(pos))
                if math.isfinite(pos):
                    ln.setValue(pos)
                    ln.setPen(pg.mkPen(qcolor(color, a), width=1.4, style=style))
            nc = self._normal[i]
            if self.options.get("normal") and len(v) > 2 and std > 0:
                xs = np.linspace(lo, hi, 200)
                pdf = np.exp(-0.5 * ((xs - mean) / std) ** 2) / (std * math.sqrt(2 * math.pi))
                nc.setData(xs, pdf * len(v) * (hi - lo) / bins)
                nc.setPen(pg.mkPen("#ffffff", width=1.2, style=Qt.PenStyle.DotLine))
            else:
                nc.setData([], [])
        self.host.legend.setVisible(len(chans) > 1)
        self.host.legend.set_items(legend)
        self.axis_x.set_unit(chans[0].unit if len({c.unit for c in chans}) == 1 else "")
        self.plot.getAxis("left").set_unit("")
        set_axis_label(self.plot, "left", "count")
        self.plot.setXRange(lo, hi, padding=0.02)
        self.plot.setYRange(0.0, top * 1.12, padding=0)


# ================================================================================================================ peaks
class PeaksPanel(ChannelPanel):
    """Peak detection on one channel: the signal with its peaks marked, and the last peaks (when, how high, how long since the one before)."""
    panel_type = "w_peaks"
    default_title = "Peak Detection"
    refresh_div = 8
    single = True
    default_window = 30.0
    default_options = {"sigma": 2.0, "gap": 2.0}

    def build(self) -> QtWidgets.QWidget:
        self.plot = new_plot()
        self.axis: SeriesAxis = self.plot.getAxis("left")
        self.plot.setLabel("bottom", "seconds ago")
        self.curve = pg.PlotCurveItem(pen=pg.mkPen("#2f7bff", width=1.5), connect="finite")
        self.marks = pg.ScatterPlotItem(size=10, pen=pg.mkPen("#ffffff", width=1.2), brush=pg.mkBrush("#ff9a1f"), symbol="t1")
        self.thr = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen("#ff5d73", width=1.2, style=Qt.PenStyle.DashLine))
        for it in (self.curve, self.marks, self.thr):
            self.plot.addItem(it, ignoreBounds=True)
        self.table = QtWidgets.QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["When", "Peak", "Interval"])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        self.table.verticalHeader().setDefaultSectionSize(22)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.summary = QtWidgets.QLabel("")
        self.summary.setProperty("dim", True)
        side = QtWidgets.QWidget()
        sl = QtWidgets.QVBoxLayout(side)
        sl.setContentsMargins(4, 4, 6, 4)
        sl.addWidget(self.summary)
        sl.addWidget(self.table, 1)
        side.setMinimumWidth(270)
        side.setMaximumWidth(340)
        host = QtWidgets.QWidget()
        hl = QtWidgets.QHBoxLayout(host)
        hl.setContentsMargins(6, 4, 0, 4)
        hl.addWidget(self.plot, 1)
        hl.addWidget(side)
        self.yfit = YFit()
        return host

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        _menu_radio(menu, "Threshold", [(s, f"mean + {s:g} σ") for s in (1.0, 1.5, 2.0, 3.0)], float(self.options.get("sigma", 2.0)),
                    lambda k: self.set_option("sigma", k))
        _menu_radio(menu, "Closest two peaks", [(g, f"{g:g} s") for g in (0.1, 0.5, 1.0, 2.0, 5.0, 10.0)],
                    float(self.options.get("gap", 2.0)), lambda k: self.set_option("gap", k))

    def update_view(self, chans: List[ChannelData]) -> None:
        c = chans[0]
        t, v = c.values(self.window_s, 6000)
        self.axis.set_unit(c.unit)
        if len(t) < 3:
            self.curve.setData([], [])
            self.marks.setData([], [])
            return
        ok = np.isfinite(v)
        mean, std = float(v[ok].mean()), float(v[ok].std())
        thr = mean + float(self.options.get("sigma", 2.0)) * std
        idx = find_peaks_np(t, v, thr, float(self.options.get("gap", 2.0)))
        self.curve.setData(t, v)
        if idx:
            self.marks.setData(t[idx], v[idx])
        else:
            self.marks.setData([], [])
        self.thr.setValue(thr)
        lo, hi = finite_range([v])
        self.plot.setXRange(-self.window_s, 0.0, padding=0)
        self.yfit.fit(self.plot, lo, max(hi, thr))
        pk_t = t[idx]
        rows = list(zip(pk_t[::-1], v[idx][::-1], (np.diff(pk_t)[::-1].tolist() + [math.nan]) if len(pk_t) else []))
        rows = rows[:40]
        self.table.setRowCount(len(rows))
        for r, (pt, pv, dt) in enumerate(rows):
            n, u = si_split(float(pv), c.unit)
            for col, text in enumerate((f"{pt:.1f} s", f"{n} {u}".strip(), "" if not math.isfinite(dt) else f"{dt:.2f} s")):
                it = self.table.item(r, col)
                if it is None:
                    it = QtWidgets.QTableWidgetItem()
                    self.table.setItem(r, col, it)
                it.setText(text)
                it.setTextAlignment(int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
        thr_n, thr_u = si_split(thr, c.unit)
        mean_iv = f", every {float(np.diff(pk_t).mean()):.2f} s" if len(pk_t) > 1 else ""
        self.summary.setText(f"{len(idx)} peak{'s' if len(idx) != 1 else ''} above {thr_n} {thr_u}{mean_iv}")


# ================================================================================================= signal statistics
class SignalStatsPanel(ChannelPanel):
    """Statistics of every chosen channel over the window: last, min, max, mean, σ, RMS, peak to peak, median, reading rate."""
    panel_type = "w_signal"
    default_title = "Signal Statistics"
    default_count = 6
    refresh_div = 8
    COLS = (("last", "Last"), ("min", "Min"), ("max", "Max"), ("mean", "Mean"), ("std", "Std dev"), ("rms", "RMS"),
            ("pkpk", "Pk-Pk"), ("median", "Median"), ("rate", "Rate"), ("n", "Count"))

    def build(self) -> QtWidgets.QWidget:
        self.table = QtWidgets.QTableWidget(0, 1 + len(self.COLS))
        self.table.setHorizontalHeaderLabels(["Channel"] + [c[1] for c in self.COLS])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        self.table.verticalHeader().setDefaultSectionSize(26)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        for col in range(1, 1 + len(self.COLS)):
            hh.setSectionResizeMode(col, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        return self.table

    def update_view(self, chans: List[ChannelData]) -> None:
        self.table.setRowCount(len(chans))
        for row, c in enumerate(chans):
            st = c.stats(self.window_s)
            cells = [(c.label, channel_color(row), Qt.AlignmentFlag.AlignLeft)]
            for key, _label in self.COLS:
                if st is None:
                    text = "—"
                elif key == "n":
                    text = f"{int(st['n'])}"
                elif key == "rate":
                    text = f"{st['rate']:.1f} Hz" if st["rate"] >= 0.1 else f"{st['rate'] * 60:.1f} /min"
                else:
                    n, u = si_split(st[key], c.unit)
                    text = f"{n} {u}".strip()
                cells.append((text, TEXT, Qt.AlignmentFlag.AlignRight))
            for col, (text, color, align) in enumerate(cells):
                it = self.table.item(row, col)
                if it is None:
                    it = QtWidgets.QTableWidgetItem()
                    self.table.setItem(row, col, it)
                it.setText(text)
                it.setForeground(QtGui.QBrush(QtGui.QColor(color)))
                it.setTextAlignment(int(align | Qt.AlignmentFlag.AlignVCenter))
