"""Eye Diagram card: the frames of an oscilloscope channel folded on the unit interval (the time of one bit) and drawn as a colour-graded
density, with the eye's height, width and jitter underneath - for a serial or any other digital signal.

The card follows a scope like the Oscilloscope card does (the device menu; frames reach it through the ``ScopeStore`` listener on the worker
thread, which only queues them - the UI timer folds as many as fit in a few milliseconds and repaints). The bit rate is found from the edges
(*Automatic*) or given; either way the clock is recovered from the edges of each frame, so a bit rate a few percent off or a drifting
transmitter still gives a still eye. A recording shows the eye of the frames it holds. The analysis is ``analysis/eye.py``; scripts reach
both through ``ampersift.eye`` and ``ampersift.workspace.panel("eye", ...)``.
"""
from __future__ import annotations

import collections
import math
import re
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis import eye as eyelib
from ...analysis import eye_mask as masklib
from ...storage.scope_store import ScopeStore
from ..chartkit import fill_device_menu
from ..context import AppContext, SourceRef
from ..theme import TEXT
from .base import Panel
from .scope_view import Graticule, axis_strings
from .w_plots import new_plot, set_axis_label

BUDGET_S = 0.03                               # the most time one refresh spends folding frames
PAINT_S = 0.12                                # the image is redrawn at most this often
HISTORY_FRAMES = 300                          # frames of a recording that make its eye
PERSISTENCE = (("Infinite", 0), ("1000 frames", 1000), ("200 frames", 200), ("50 frames", 50), ("10 frames", 10), ("1 frame", 1))
INTENSITY = (("Square root (shows the faint tails)", "sqrt"), ("Linear", "linear"), ("Logarithmic", "log"))
BIT_RATES = (9600.0, 115200.0, 1e6, 10e6, 100e6)
SPANS = (1, 2, 3)
MASKS = (("Off", ""), ("Hexagon", "hexagon"), ("Diamond", "diamond"), ("Rectangle", "rectangle"))
MASK_SCALES = (0.5, 0.75, 1.0, 1.25, 1.5)
MASK_EVERY_S = 0.3                            # the mask test (about 20 ms) is repeated at most this often while frames arrive
MASK_PASS, MASK_FAIL = "#2ecc71", "#ff5d73"
EYE_DIVS_Y = 10                               # the grid: ten volt divisions, four divisions per unit interval across (as the scope's screen has ten and ten)
DEFAULTS = {"channel": "CH1", "bit_rate": 0.0, "ui_span": 2, "persistence": 200, "intensity": "sqrt", "mask": "", "mask_scale": 1.0}


def parse_bit_rate(text: str) -> float:
    """``"115200"``, ``"1M"``, ``"2.5 Mbps"``, ``"10k"`` -> bits per second; ``""`` / ``"auto"`` -> 0 (find it from the edges). ValueError otherwise."""
    t = str(text).strip().lower().replace(" ", "").replace("_", "")
    if t in ("", "auto", "automatic", "0"):
        return 0.0
    m = re.fullmatch(r"([0-9]*\.?[0-9]+(?:e[+-]?[0-9]+)?)([kmg]?)(?:bit/s|bits|bps|baud|hz|b/s)?", t)
    if not m:
        raise ValueError(f"not a bit rate: {text!r} (like 115200, 1M, 2.5 Mbps or auto)")
    return float(m.group(1)) * {"": 1.0, "k": 1e3, "m": 1e6, "g": 1e9}[m.group(2)]


def eng(value: float, unit: str) -> str:
    """``eng(1e-6, "s")`` -> ``"1 µs"``, ``eng(999988, "bit/s")`` -> ``"1 Mbit/s"``: four significant digits, an SI prefix chosen after rounding."""
    if not math.isfinite(value) or value == 0:
        return f"0 {unit}" if value == 0 else f"— {unit}"
    for scale, prefix in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n")):
        if abs(value) >= scale * 0.99995:
            break
    else:
        scale, prefix = 1e-12, "p"
    return f"{value / scale:.4g} {prefix}{unit}"


def rate_text(rate: float) -> str:
    """``1000000`` -> ``"1 Mbit/s"``; 0 -> ``"Automatic"``."""
    return eng(float(rate), "bit/s") if rate else "Automatic"


def _lut() -> np.ndarray:
    """The colour grade of a scope's eye: blue, cyan-green, yellow, orange, red; the first entry (no samples there) is transparent, so the grid shows through."""
    cmap = pg.ColorMap([0.0, 0.10, 0.30, 0.55, 0.80, 1.0], [(8, 14, 32), (20, 50, 160), (20, 190, 190), (110, 225, 80), (255, 190, 40), (255, 60, 40)])
    lut = cmap.getLookupTable(nPts=256, alpha=True)
    lut[0, 3] = 0
    return lut


def nice_step(x: float) -> float:
    """The smallest of 1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8 x 10^n that is at least ``x`` (1 for a number that is not above 0): the steps of a scope's volts per division."""
    if not (x > 0 and math.isfinite(x)):
        return 1.0
    e = math.floor(math.log10(x))
    f = x / 10.0 ** e
    for m in (1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        if f <= m * (1 + 1e-9):
            return m * 10.0 ** e
    return 10.0 ** (e + 1)


def grid_range(y0: float, y1: float, divisions: int = EYE_DIVS_Y) -> Tuple[float, float, float]:
    """``(low, high, volts per division)``: ``divisions`` divisions of a round number of volts (0.6, 1, 2.5 ...) that hold ``y0`` .. ``y1``, the lines at whole multiples of the division."""
    vdiv = nice_step((y1 - y0) / max(divisions - 1, 1))
    for _ in range(12):
        lo = round(0.5 * (y0 + y1) / vdiv) * vdiv - (divisions // 2) * vdiv
        if lo <= y0 + 1e-9 * vdiv and lo + divisions * vdiv >= y1 - 1e-9 * vdiv:
            break
        vdiv = nice_step(vdiv * 1.01)                                                # (the next step)
    return lo, lo + divisions * vdiv, vdiv


class EyeDiagramPanel(Panel):
    panel_type = "eye"
    default_title = "Eye Diagram"
    has_header = False                    # the card is the eye and nothing else: its options are in the title bar's menu (fill_card_menu)

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ref: Optional[SourceRef] = None
        self._pending_ref: Optional[SourceRef] = None
        self.pinned = False
        self.opts: Dict = dict(DEFAULTS)
        self._store: Optional[ScopeStore] = None
        self._queue: collections.deque = collections.deque(maxlen=12)        # frames from the worker thread
        self._backlog: collections.deque = collections.deque()               # the frames of a recording, folded a few per refresh
        self.frozen = False
        self.acc = eyelib.EyeAccumulator()
        self._painted = (-1, 0.0)
        self._paint_t = 0.0
        self._message = ""
        self._axis_label = ""
        self._mask_result: Optional[masklib.MaskResult] = None
        self._mask_key: Optional[tuple] = None
        self._mask_t = 0.0
        self._mask_items: List[pg.PlotCurveItem] = []

        self.plot = new_plot(left_axis=False)
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self.plot.showGrid(False, False)
        set_axis_label(self.plot, "left", "Amplitude (V)")
        self.grid = Graticule(nx=4 * int(DEFAULTS["ui_span"]), ny=EYE_DIVS_Y)                 # (the scope's screen: dark, division lines, centre axes with ticks, a border)
        self.plot.addItem(self.grid, ignoreBounds=True)
        self._grid_key = None
        self.img = pg.ImageItem(axisOrder="row-major")
        self.img.setLookupTable(_lut())
        self.plot.addItem(self.img)
        self.badge = pg.TextItem(anchor=(1.0, 0.0), border=pg.mkPen("#24406f"), fill=pg.mkBrush(11, 20, 39, 220))        # (the persistence in the corner, as a scope shows it)
        self.badge.setFont(QtGui.QFont("Segoe UI", 9))
        self.badge.setZValue(20)
        self.badge.setVisible(False)
        self.plot.addItem(self.badge, ignoreBounds=True)
        self.readout = QtWidgets.QLabel("")
        self.readout.setWordWrap(True)
        self.readout.setContentsMargins(10, 3, 10, 5)
        self.readout.setStyleSheet(f"color:{TEXT}; font-size:12px; background:transparent;")
        self._root.addWidget(self.plot, 1)
        self._root.addWidget(self.readout)

        ctx.sources_changed.connect(self._pick_default)
        ctx.sessions_changed.connect(self._pick_default)
        ctx.focus_source_changed.connect(self._focus_changed)
        self._set_range(0.0, 1.0)
        self._pick_default()
        self._show_message()

    # ================================================================== the card's menu
    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's options in its title-bar menu: the scope, the channel, the bit rate (automatic: found from the edges; a clock is folded on its period), the unit
        intervals drawn (2 UI: half an eye, a whole eye, half an eye), the persistence, the colour scale and the eye mask test, then Clear and Freeze."""
        rate = rate_text(float(self.opts["bit_rate"])) if self.opts["bit_rate"] else "automatic"
        mask = dict((k, label) for label, k in MASKS)[self.opts["mask"]]
        for title, builder in (("Device", self._device_menu), (f"Channel: {self.opts['channel']}", self._channel_menu), (f"Bit rate: {rate}", self._rate_menu),
                               (f"Unit intervals: {self.opts['ui_span']}", self._span_menu), ("Persistence", self._persist_menu), ("Intensity", self._intensity_menu),
                               (f"Mask: {mask}" if self.opts["mask"] else "Mask", self._mask_menu)):
            builder(menu.addMenu(title))
        menu.addSeparator()
        menu.addAction("Clear", self.clear)
        freeze = menu.addAction("Freeze")
        freeze.setCheckable(True)
        freeze.setChecked(self.frozen)
        freeze.toggled.connect(self._set_frozen)

    # ================================================================== the device
    def _refs(self) -> List[SourceRef]:
        out: List[SourceRef] = []
        for sid, sess in self.ctx.sessions.items():
            out.extend((sid, s) for s in sess.scope_ids())
        return out

    def store(self) -> Optional[ScopeStore]:
        if self.ref is None:
            return None
        sess = self.ctx.session(self.ref[0])
        return sess.scopes.get(self.ref[1]) if sess else None

    def _live(self) -> bool:
        return self.ref is not None and self.ref[0] == "live"

    def _pick_default(self, *_a) -> None:
        refs = self._refs()
        if self._pending_ref is not None and self._pending_ref in refs:
            self.ref, self._pending_ref = self._pending_ref, None
        elif self.ref not in refs:
            if self._pending_ref is not None:
                self.ref = None
            else:
                focus = ("live", self.ctx.focus_source)
                self.ref = focus if focus in refs else (refs[0] if refs else None)
        self._attach()
        self._retitle()

    def _focus_changed(self, source_id: str) -> None:
        ref = ("live", source_id)
        if not self.pinned and ref in self._refs() and ref != self.ref:
            self.set_device(ref)

    def set_device(self, ref: SourceRef, pin: bool = False) -> None:
        if pin:
            self.pinned = True
        if ref != self.ref:
            self.ref, self._pending_ref = ref, None
            self._attach()
            self._retitle()

    def _attach(self) -> None:
        st = self.store()
        if st is self._store:
            return
        if self._store is not None:
            self._store.remove_listener(self._on_store)
        self._store = st
        if st is not None and self._live():
            st.add_listener(self._on_store)
        self._reload()

    def _retitle(self) -> None:
        self.auto_title("Eye Diagram", self.ctx.source_name(self.ref) if self.ref else "")

    def on_sessions_changed(self) -> None:
        self._pick_default()

    def _on_store(self, _store, frame) -> None:
        """Worker thread: queue the frame (the UI timer folds it)."""
        if not frame.roll and not self.frozen:
            self._queue.append(frame)

    # ================================================================== the menus
    def _device_menu(self, menu: QtWidgets.QMenu) -> None:
        fill_device_menu(menu, self._refs(), self.ref, lambda r: self.ctx.source_name(r) + ("" if r[0] == "live" else f"  [{r[0]}]"),
                         lambda r: self.set_device(r, pin=True), "(no oscilloscope or recording)")

    def _channels(self) -> List[str]:
        st = self.store()
        f = st.latest() if st is not None else None
        names = list(f.channels) if f is not None else []
        return names or ["CH1", "CH2"]

    def _channel_menu(self, menu: QtWidgets.QMenu) -> None:
        for name in self._channels():
            act = menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(name == self.opts["channel"])
            act.triggered.connect(lambda _c=False, n=name: self.set_option("channel", n))

    def _rate_menu(self, menu: QtWidgets.QMenu) -> None:
        cur = float(self.opts["bit_rate"] or 0.0)
        a = menu.addAction("Automatic (from the edges)")
        a.setCheckable(True)
        a.setChecked(cur == 0.0)
        a.triggered.connect(lambda _c=False: self.set_option("bit_rate", 0.0))
        for rate in BIT_RATES:
            act = menu.addAction(rate_text(rate))
            act.setCheckable(True)
            act.setChecked(cur == rate)
            act.triggered.connect(lambda _c=False, r=rate: self.set_option("bit_rate", r))
        menu.addSeparator()
        menu.addAction("Other…", self._ask_rate)

    def _ask_rate(self) -> None:
        text, ok = QtWidgets.QInputDialog.getText(self, "Bit rate", "Bits per second (115200, 1M, 2.5 Mbps ... or auto):",
                                                  text="" if not self.opts["bit_rate"] else f"{self.opts['bit_rate']:g}")
        if not ok:
            return
        try:
            self.set_option("bit_rate", parse_bit_rate(text))
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Bit rate", str(exc))

    def _span_menu(self, menu: QtWidgets.QMenu) -> None:
        for n in SPANS:
            act = menu.addAction(f"{n} unit interval{'s' if n > 1 else ''}")
            act.setCheckable(True)
            act.setChecked(n == self.opts["ui_span"])
            act.triggered.connect(lambda _c=False, k=n: self.set_option("ui_span", k))

    def _persist_menu(self, menu: QtWidgets.QMenu) -> None:
        for label, frames in PERSISTENCE:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(frames == self.opts["persistence"])
            act.triggered.connect(lambda _c=False, n=frames: self.set_option("persistence", n))

    def _intensity_menu(self, menu: QtWidgets.QMenu) -> None:
        for label, key in INTENSITY:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(key == self.opts["intensity"])
            act.triggered.connect(lambda _c=False, k=key: self.set_option("intensity", k))

    def _mask_menu(self, menu: QtWidgets.QMenu) -> None:
        for label, key in MASKS:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(key == self.opts["mask"])
            act.triggered.connect(lambda _c=False, k=key: self.set_option("mask", k))
        menu.addSeparator()
        for scale in MASK_SCALES:
            act = menu.addAction(f"Size {scale * 100:g} %")
            act.setCheckable(True)
            act.setChecked(scale == self.opts["mask_scale"])
            act.setEnabled(bool(self.opts["mask"]))
            act.triggered.connect(lambda _c=False, s=scale: self.set_option("mask_scale", s))

    # ================================================================== options and the accumulator
    def set_option(self, name: str, value) -> None:
        """Change a display option (``channel``, ``bit_rate``, ``ui_span``, ``persistence``, ``intensity``, ``mask``, ``mask_scale``); the eye starts
        again where the data it holds no longer fits."""
        if name not in DEFAULTS:
            raise KeyError(name)
        value = type(DEFAULTS[name])(value) if name != "channel" else str(value)
        if name == "mask" and value not in [k for _l, k in MASKS]:
            raise ValueError(f"unknown eye mask {value!r}; the masks are {', '.join(k for _l, k in MASKS if k)} (or '' for none)")
        if name == "mask_scale" and not value > 0:
            raise ValueError("the size of the mask is a number above 0")
        if value == self.opts[name]:
            return
        self.opts[name] = value
        if name in ("intensity", "mask", "mask_scale"):
            self._painted, self._mask_key = (-1, 0.0), None
        else:
            self._reload()
        self._update_buttons()

    def _decay(self) -> float:
        n = int(self.opts["persistence"])
        return 1.0 if n <= 0 else (0.0 if n == 1 else 1.0 - 1.0 / n)

    def _new_accumulator(self) -> None:
        self.acc = eyelib.EyeAccumulator(span=int(self.opts["ui_span"]), decay=self._decay())
        self._queue.clear()
        self._painted = (-1, 0.0)
        self._show_message()

    def _reload(self) -> None:
        """New settings or a new device: a new accumulator; a recording is folded again from its frames."""
        self._new_accumulator()
        self._backlog.clear()
        st = self._store
        if st is not None and not self._live():
            self._backlog.extend(st.frames_between(0, 2 ** 62, limit=HISTORY_FRAMES))

    def clear(self) -> None:
        """Forget the eye and start again (a recording's eye stays empty)."""
        self._new_accumulator()
        self._backlog.clear()

    def _set_frozen(self, on: bool) -> None:
        self.frozen = bool(on)
        if on:
            self._queue.clear()

    def _update_buttons(self) -> None:
        """An option changed: what the card shows of its options - the persistence in the corner of the plot."""
        if hasattr(self, "badge"):
            self.badge.setHtml(self._badge_html())

    # ================================================================== folding and drawing
    def refresh(self) -> None:
        if not self.isVisible() or self.ctx.display_paused:
            return
        self.process()
        self.paint()

    def process(self, budget_s: float = BUDGET_S) -> int:
        """Fold the queued frames (and the backlog of a recording) for at most ``budget_s``; the number folded."""
        done, t0 = 0, time.perf_counter()
        while time.perf_counter() - t0 < budget_s:
            if self._backlog:
                f = self._backlog.popleft()
            elif self._queue and not self.frozen:
                try:
                    f = self._queue.popleft()
                except IndexError:
                    break
            else:
                break
            if getattr(f, "peak", False) or getattr(f, "roll", False):
                self.acc.skipped += 1
                self.acc.last_error = ("peak-detect frames hold (min, max) pairs: switch the scope's acquisition to Sample"
                                       if getattr(f, "peak", False) else "roll data has no frames to fold: stop roll mode")
                continue
            ch = self.opts["channel"] if self.opts["channel"] in f.channels else next(iter(f.channels), None)
            if ch is None:
                continue
            self.acc.try_add(f.channels[ch], f.sample_rate, f.trigger_index, float(self.opts["bit_rate"]) or None)
            done += 1
        return done

    def _set_range(self, y0: float, y1: float) -> None:
        span = int(self.opts["ui_span"])
        lo, hi, vdiv = grid_range(y0, y1)
        key = (span, lo, hi, self.plot.width() // 40, self.plot.height() // 20)
        if key != self._grid_key:                                                    # (the grid follows the signal's range and the card's size)
            self._grid_key = key
            nx = 4 * span
            if self.grid.nx != nx:
                self.grid.nx = nx
            self.grid.set_extent(0.0, float(span), lo, hi)
            xs = [i * span / nx for i in range(nx + 1)]
            skip_x = 1 if self.plot.width() / (nx + 1) > 40 else 2
            self.plot.getAxis("bottom").setTicks([[(x, f"{x:g}" if i % skip_x == 0 else "") for i, x in enumerate(xs)]])
            ys = [lo + j * vdiv for j in range(EYE_DIVS_Y + 1)]
            skip_y = 1 if self.plot.height() / (EYE_DIVS_Y + 1) >= 20 else 2
            text = axis_strings(ys, vdiv, "V")
            self.plot.getAxis("left").setTicks([[(y, t if j % skip_y == 0 else "") for j, (y, t) in enumerate(zip(ys, text))]])
        pad_x, pad_y = 0.008 * span, 0.008 * (hi - lo)
        self.plot.setXRange(-pad_x, span + pad_x, padding=0)
        self.plot.setYRange(lo - pad_y, hi + pad_y, padding=0)
        self.badge.setPos(span - 0.012 * span, hi - 0.02 * (hi - lo))
        self.badge.setHtml(self._badge_html())

    def _badge_html(self) -> str:
        frames = int(self.opts["persistence"])
        text = "infinite" if frames <= 0 else f"{frames} frame{'s' if frames != 1 else ''}"
        return f"<span style='color:#ffd23f'>&#9679;</span>&nbsp;<span style='color:#cfe0ff'>Persistence: {text}</span>"

    def _scaled(self) -> np.ndarray:
        c = self.acc.counts
        m = float(c.max())
        if m <= 0:
            return np.zeros_like(c)
        mode = self.opts["intensity"]
        if mode == "linear":
            return c / m
        if mode == "log":
            return np.log1p(c / m * 200.0) / np.log1p(200.0)
        return np.sqrt(c / m)

    def paint(self, force: bool = False) -> None:
        key = (self.acc.frames, float(self.acc.skipped))
        now = time.monotonic()
        if not force and (key == self._painted or now - self._paint_t < PAINT_S):
            return
        self._painted, self._paint_t = key, now
        if self.acc.frames == 0 or self.acc.y_range is None:
            self.img.setVisible(False)
            self.badge.setVisible(False)
            self._set_range(*(self.acc.y_range or (0.0, 1.0)))                       # (an empty eye still has its grid, for the unit intervals chosen)
            self._clear_mask_items()
            self._show_message()
            return
        y0, y1 = self.acc.y_range
        span = self.acc.span
        self.img.setVisible(True)
        self.badge.setVisible(True)
        self.img.setImage(self._scaled(), levels=(0.0, 1.0), autoLevels=False)
        self.img.setRect(QtCore.QRectF(0.0, y0, float(span), y1 - y0))
        self._set_range(y0, y1)
        m = self.acc.metrics()
        ui = m.get("ui_s", 0.0)
        if m.get("clock"):
            label = f"Time (periods)  -  1 period = {self._fmt(ui, 's')}"
        else:
            label = f"Time (UI)  -  1 UI = {self._fmt(ui, 's')}" if ui else "Time (UI)"
        if label != self._axis_label:
            self._axis_label = label
            set_axis_label(self.plot, "bottom", label)
        self._paint_mask(m)
        self._set_status(self._status_text(m))

    # ---- the mask test
    def mask_result(self, fresh: bool = False) -> Optional[masklib.MaskResult]:
        """The eye mask test of what the eye holds (None: no mask chosen, or nothing folded yet). It is repeated at most every ``MASK_EVERY_S``
        while frames arrive; ``fresh`` tests now."""
        name = self.opts["mask"]
        if not name or self.acc.frames == 0:
            self._mask_result = None
            return None
        what = (name, self.opts["mask_scale"], self.acc.span)
        key = (self.acc.frames, self.acc.skipped) + what
        now = time.monotonic()
        if key != self._mask_key and (fresh or self._mask_key is None or self._mask_key[2:] != what or now - self._mask_t >= MASK_EVERY_S):
            try:
                self._mask_result = masklib.evaluate(self.acc, masklib.make(name, self.opts["mask_scale"]))
            except ValueError:
                self._mask_result = None
            self._mask_key, self._mask_t = key, now
        return self._mask_result

    def _clear_mask_items(self) -> None:
        for item in self._mask_items:
            self.plot.removeItem(item)
        self._mask_items = []

    def _paint_mask(self, m: Dict[str, float]) -> None:
        """Draw the mask over the eye - green while it passes, red when the eye enters it - and its top / bottom limits as dashed lines."""
        result = self.mask_result()
        self._clear_mask_items()
        if result is None or "low_v" not in m or not m["high_v"] > m["low_v"]:
            return
        mask = masklib.make(self.opts["mask"], self.opts["mask_scale"])
        low, amp = m["low_v"], m["high_v"] - m["low_v"]
        colour = MASK_PASS if result.passed else MASK_FAIL
        pen = pg.mkPen(colour, width=2)
        span = self.acc.span
        for k in range(-1, span + 1):                                           # (the middle of an eye is at k + shift + 0.5: every eye of the display, also the halves at its edges)
            off = k + self.acc.shift
            if not (off + 1.0 > 0.0 and off < span):
                continue
            for poly in mask.polygons:
                pts = list(poly) + [poly[0]]
                self._mask_items.append(pg.PlotCurveItem([u + off for u, _v in pts], [low + v * amp for _u, v in pts], pen=pen))
        dash = pg.mkPen(colour, width=1, style=QtCore.Qt.PenStyle.DashLine)
        for level in (mask.top, mask.bottom):
            if level is not None:
                self._mask_items.append(pg.PlotCurveItem([0.0, float(span)], [low + level * amp] * 2, pen=dash))
        for item in self._mask_items:
            self.plot.addItem(item)

    @staticmethod
    def _fmt(value: float, unit: str) -> str:
        return eng(float(value), unit)

    def _status_text(self, m: Dict[str, float]) -> str:
        """The one line under the plot while there is an eye: only the verdict of the mask test when one is chosen (the numbers of the eye are ``metrics()``)."""
        if not m:
            return self._message
        if not self.opts["mask"]:
            return ""
        res = self.mask_result()
        if res is None:
            return "mask: not for a clock - set the bit rate to twice its frequency" if m.get("clock") else ""
        return (f"mask {res.mask}: " + ("PASS" if res.passed else f"FAIL, {res.hit_ratio * 100:.3g} % of the samples inside")
                + (f", margin {res.margin_pct:+.0f} %" if res.margin_pct > -100.0 else ", the limits are hit"))

    def _set_status(self, text: str) -> None:
        self.readout.setText(text)
        self.readout.setVisible(bool(text))

    def _show_message(self) -> None:
        if self.ref is None:
            self._message = "No oscilloscope: add one in the sidebar (or open a recording that holds scope frames)."
        elif self.acc.last_error:
            self._message = f"Waiting for a digital signal on {self.opts['channel']}: {self.acc.last_error}"
        else:
            self._message = f"Waiting for frames of {self.ctx.source_name(self.ref)} ({self.opts['channel']}) ..."
        self._set_status(self._message)

    # ================================================================== results and config
    def metrics(self) -> Dict[str, float]:
        """The eye's measurements (see ``analysis.eye.EyeAccumulator.metrics``), with ``mask_pass`` (1 or 0), ``mask_hit_ratio`` and ``mask_margin_pct``
        when a mask is chosen; empty before a frame has been folded."""
        m = self.acc.metrics()
        res = self.mask_result(fresh=True) if m else None
        if res is not None:
            m.update(mask_pass=1.0 if res.passed else 0.0, mask_hit_ratio=res.hit_ratio, mask_margin_pct=res.margin_pct)
        return m

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(device=list(self.ref) if self.ref else (list(self._pending_ref) if self._pending_ref else None), pinned=self.pinned,
                   **{k: v for k, v in self.opts.items()})
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.pinned = bool(cfg.get("pinned", self.pinned))
        for k, default in DEFAULTS.items():
            if k in cfg and cfg[k] is not None:
                try:
                    self.opts[k] = type(default)(cfg[k]) if k != "channel" else str(cfg[k])
                except (TypeError, ValueError):
                    pass
        if self.opts["ui_span"] not in SPANS:
            self.opts["ui_span"] = DEFAULTS["ui_span"]
        if self.opts["intensity"] not in [k for _l, k in INTENSITY]:
            self.opts["intensity"] = DEFAULTS["intensity"]
        if self.opts["mask"] not in [k for _l, k in MASKS]:
            self.opts["mask"] = DEFAULTS["mask"]
        if not self.opts["mask_scale"] > 0:
            self.opts["mask_scale"] = DEFAULTS["mask_scale"]
        self._mask_key = None
        want = None
        if cfg.get("device"):
            want = (str(cfg["device"][0]), str(cfg["device"][1]))
        elif cfg.get("source"):                                          # (a script: source=<the id of a scope>: that one, and no other)
            want = ("live", str(cfg["source"]))
            self.pinned = True
        if want is not None and want != self.ref:
            self._pending_ref, self.ref = want, None
            self.pinned = True
        self._pick_default()
        self._update_buttons()
        self._reload()

    def cleanup(self) -> None:
        super().cleanup()
        if self._store is not None:
            self._store.remove_listener(self._on_store)
            self._store = None
        for sig, slot in ((self.ctx.sources_changed, self._pick_default), (self.ctx.sessions_changed, self._pick_default),
                          (self.ctx.focus_source_changed, self._focus_changed)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
