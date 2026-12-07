"""Logic Signals: synchronised digital waveforms - PPK2 logic inputs (GPIO) and UART activity lanes.

UART lanes show *received* traffic: one pulse per log line, from the line's start time for the estimated wire
time of its bytes (``(len + 2) * bits_per_char / baud``).  They show when the target was transmitting on its TX
pin; they are derived from timestamps, not sampled as a waveform.
"""
from __future__ import annotations

from typing import Dict, List, Optional

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

from ..chartkit import StatRow
from ..context import AppContext
from ..theme import BLUE, CYAN, GREEN, ORANGE, PURPLE
from .timebase import TimeAxisPanel

Qt = QtCore.Qt
GPIO_COLORS = [GREEN, BLUE, ORANGE, "#ff6fb5", "#ffd23f", CYAN, PURPLE, "#7ee0c3"]
MAX_UART_PULSES = 6000


class LogicPanel(TimeAxisPanel):
    panel_type = "logic"
    default_title = "Logic Signals"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.lanes: List[dict] = []
        self._items: List = []
        self.plot.showGrid(x=True, y=False, alpha=0.10)
        self.plot.setMenuEnabled(False)
        self.axis_y.setStyle(tickLength=0)
        self.axis_y.setWidth(118)
        self.header.setVisible(False)
        self.msg = QtWidgets.QLabel("")
        self.msg.setProperty("dim", True)
        self.msg.setContentsMargins(8, 0, 8, 2)
        self._root.addWidget(self.msg)
        self._auto_lanes = True
        self.glw.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.glw.customContextMenuRequested.connect(self._context_menu)
        self._default_lanes()

    # ------------------------------------------------------------------- lanes
    def on_sessions_changed(self) -> None:
        if self._auto_lanes:                      # a panel nobody customised follows the live devices
            self._default_lanes()
        self.lanes = [l for l in self.lanes if self.ctx.session(l["session"]) is not None]
        self._last_sig = None
        self._dirty = True

    def _names(self) -> dict:
        return self.ctx.settings.data.setdefault("logic_names", {})

    def _default_lanes(self) -> None:
        self.lanes = []
        for sid in self.ctx.live.stream_ids():
            if self.ctx.live.streams[sid].with_logic:
                self.lanes += [{"kind": "ppk", "session": "live", "source": sid, "ch": c} for c in range(3)]
                break
        for uid in self.ctx.live.uart_ids():
            self.lanes.append({"kind": "uart", "session": "live", "source": uid})

    def lane_name(self, lane: dict) -> str:
        sess = self.ctx.session(lane["session"])
        if lane["kind"] == "uart":
            return f"{sess.source_name(lane['source']) if sess else lane['source']} RX"
        key = f"{lane['source']}:{lane['ch']}"
        custom = self._names().get(key)
        if custom:
            return custom
        dev = sess.source_name(lane["source"]) if sess else lane["source"]
        multi = len([s for s in (sess.stream_ids() if sess else [])]) > 1
        return f"{dev} D{lane['ch']}" if multi else f"D{lane['ch']}"

    def lane_color(self, lane: dict) -> str:
        if lane["kind"] == "uart":
            return self.ctx.session(lane["session"]).source_color(lane["source"]) if self.ctx.session(lane["session"]) else CYAN
        return GPIO_COLORS[lane["ch"] % len(GPIO_COLORS)]

    def _valid(self) -> List[dict]:
        out = []
        for l in self.lanes:
            sess = self.ctx.session(l["session"])
            if sess is None:
                continue
            if l["kind"] == "ppk" and l["source"] in sess.streams and sess.streams[l["source"]].with_logic:
                out.append(l)
            elif l["kind"] == "uart" and l["source"] in sess.sources and sess.log is not None:
                out.append(l)
        return out

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu chooses which logic channels and UART activity lanes are drawn."""
        self._lanes_menu(menu.addMenu("Lanes"))

    def _lanes_menu(self, menu: QtWidgets.QMenu) -> None:
        for sid, sess in self.ctx.sessions.items():
            for src in sess.stream_ids():
                if not sess.streams[src].with_logic:
                    continue
                sub = menu.addMenu(f"{sess.source_name(src)} — logic inputs")
                for c in range(8):
                    lane = {"kind": "ppk", "session": sid, "source": src, "ch": c}
                    a = sub.addAction(self.lane_name(lane) if f"{src}:{c}" in self._names() else f"D{c}")
                    a.setCheckable(True)
                    a.setChecked(self._has(lane))
                    a.toggled.connect(lambda on, l=lane: self._toggle(l, on))
            for u in sess.uart_ids():
                lane = {"kind": "uart", "session": sid, "source": u}
                a = menu.addAction(f"{sess.source_name(u)} — UART activity")
                a.setCheckable(True)
                a.setChecked(self._has(lane))
                a.toggled.connect(lambda on, l=lane: self._toggle(l, on))

    def _has(self, lane: dict) -> bool:
        return any(all(l.get(k) == lane.get(k) for k in ("kind", "session", "source", "ch")) for l in self.lanes)

    def _toggle(self, lane: dict, on: bool) -> None:
        self._auto_lanes = False
        self.lanes = [l for l in self.lanes if not all(l.get(k) == lane.get(k) for k in ("kind", "session", "source", "ch"))]
        if on:
            self.lanes.append(lane)
        self.lanes.sort(key=lambda l: (l["kind"] != "ppk", l["session"], l["source"], l.get("ch", 0)))
        self._last_sig = None
        self._dirty = True

    def _context_menu(self, pos) -> None:
        menu = QtWidgets.QMenu(self)
        scene = self.glw.mapToScene(pos)
        y = self.vb.mapSceneToView(scene).y()
        lanes = self._valid()
        n = len(lanes)
        idx = int(n - 1 - np.floor(y)) if n else -1
        if 0 <= idx < n and lanes[idx]["kind"] == "ppk":
            lane = lanes[idx]
            menu.addAction(f"Rename “{self.lane_name(lane)}”…", lambda: self._rename(lane))
            menu.addSeparator()
        self.fill_options_menu(menu)                  # (Fit, Follow live, Window, Time axis, Selection: the card menu's entries)
        sub = menu.addMenu("Lanes")
        self._lanes_menu(sub)
        menu.exec(self.glw.mapToGlobal(pos))

    # ---------------------------------------------------------- selection statistics
    def selection_stat_rows(self, a: float, b: float) -> List[StatRow]:
        """Per lane: how long a logic input was high and how often it changed, or how many lines a UART sent, in the selected window."""
        rows = []
        for lane in self._valid():
            sess = self.ctx.session(lane["session"])
            off = sess.time_offset_ns
            a_ns, b_ns = a * 1e9 - off, b * 1e9 - off
            if lane["kind"] == "ppk":
                text = self._ppk_text(sess.streams[lane["source"]], lane["ch"], a_ns, b_ns)
            else:
                log = sess.log
                lo, hi = log.lower_bound(a_ns), log.lower_bound(b_ns)
                n = int(np.count_nonzero(log.source_indices(lo, hi) == log.source_name_index(lane["source"]))) if hi > lo else 0
                text = f"{n:,} line{'s' if n != 1 else ''} · {n / max(b - a, 1e-12):.3g} /s"
            rows.append((self.lane_name(lane), self.lane_color(lane), text))
        return rows

    MAX_EXACT_SAMPLES = 4_000_000

    def _ppk_text(self, stream, ch: int, a_ns: float, b_ns: float) -> str:
        if stream.rate_hz * (b_ns - a_ns) / 1e9 > self.MAX_EXACT_SAMPLES:
            return "too long to count exactly - select a shorter window"
        total = high = edges = 0
        last = None
        for _t, _x, lg, _run in stream.iter_raw(a_ns, b_ns):
            if lg is None or not len(lg):
                continue
            bits = ((np.asarray(lg).astype(np.int64) >> ch) & 1).astype(np.int8)
            total += len(bits)
            high += int(bits.sum())
            edges += int(np.count_nonzero(np.diff(bits))) + (1 if last is not None and int(bits[0]) != last else 0)
            last = int(bits[-1])
        if not total:
            return "no samples"
        return f"high {100.0 * high / total:.1f} % · {edges:,} edge{'s' if edges != 1 else ''}"

    def _rename(self, lane: dict) -> None:
        text, ok = QtWidgets.QInputDialog.getText(self, "Rename lane", "Name (e.g. GPIO1 (Wakeup)):", text=self.lane_name(lane))
        if ok and text.strip():
            self._names()[f"{lane['source']}:{lane['ch']}"] = text.strip()
            self.ctx.save_settings()
            self._last_sig = None
            self._dirty = True

    # ------------------------------------------------------------------- hooks
    def session_ids(self) -> List[str]:
        ids = sorted({l["session"] for l in self.lanes if self.ctx.session(l["session"])})
        return ids or ["live"]

    def data_version(self) -> tuple:
        v = []
        for l in self._valid():
            sess = self.ctx.session(l["session"])
            if l["kind"] == "ppk":
                v.append(sess.streams[l["source"]].version // 20)
            else:
                v.append(sess.log.end)
        return (tuple(v), len(self.lanes))

    def redraw(self, x0: float, x1: float) -> None:
        for it in self._items:
            self.plot.removeItem(it)
        self._items.clear()
        lanes = self._valid()
        n = len(lanes)
        if n == 0:
            self.msg.setText("No logic lanes - choose them in the card menu (⋮ ▸ Lanes)")
            self.msg.setToolTip("Needs a device with logic data or a UART source")
            self.axis_y.setTicks([[]])
            return
        self.msg.setText("")
        w = max(x1 - x0, 1e-9)
        max_pts = max(100, int(self.vb.width()))
        self.vb.setYRange(-0.25, n + 0.05, padding=0)
        ticks = []
        for j, lane in enumerate(lanes):
            base = n - 1 - j
            ticks.append((base + 0.35, self.lane_name(lane)))
            col = self.lane_color(lane)
            sess = self.ctx.session(lane["session"])
            off = sess.time_offset_ns
            lo_ns, hi_ns = (x0 - 0.02 * w) * 1e9 - off, (x1 + 0.02 * w) * 1e9 - off
            if lane["kind"] == "ppk":
                self._draw_ppk(sess.streams[lane["source"]], lane["ch"], base, col, off, lo_ns, hi_ns, max_pts)
            else:
                self._draw_uart(sess, lane["source"], base, col, off, lo_ns, hi_ns)
        self.axis_y.setTicks([ticks])

    def _add(self, item) -> None:
        self.plot.addItem(item)
        self._items.append(item)

    def _draw_ppk(self, stream, ch: int, base: float, col: str, off: float, lo_ns: float, hi_ns: float, max_pts: int) -> None:
        bit = 1 << ch
        xs, ys, vx, vy = [], [], [], []
        for c in stream.logic_columns(lo_ns, hi_ns, max_pts):
            t = (c["t"] + off) / 1e9
            lo = ((c["lo"] & bit) != 0).astype(np.float64)
            hi = ((c["hi"] & bit) != 0).astype(np.float64)
            if c["raw"]:
                xx, yy = np.repeat(t, 2)[1:], np.repeat(lo, 2)[:-1]
            else:
                xx, yy = t, lo
                tog = (hi - lo) > 0
                if tog.any():
                    tt = t[tog]
                    vx.append(np.repeat(tt, 2))
                    vy.append(np.tile([base, base + 0.7], len(tt)))
            xs += [xx, np.array([np.nan])]
            ys += [base + 0.7 * yy, np.array([np.nan])]
        pen = pg.mkPen(col, width=1.6)
        if xs:
            self._add(pg.PlotCurveItem(np.concatenate(xs), np.concatenate(ys), pen=pen, connect="finite"))
        if vx:
            self._add(pg.PlotCurveItem(np.concatenate(vx), np.concatenate(vy), pen=pen, connect="pairs"))

    def _draw_uart(self, sess, src: str, base: float, col: str, off: float, lo_ns: float, hi_ns: float) -> None:
        log = sess.log
        if log is None or log.end <= log.start:
            return
        lo, hi = log.lower_bound(lo_ns), log.lower_bound(hi_ns)
        if hi - lo > MAX_UART_PULSES:
            self.msg.setText(f"UART lane thinned: {hi - lo:,} lines in view - zoom in for every pulse")
            lo = hi - MAX_UART_PULSES
        if hi <= lo:
            return
        idx = log.source_name_index(src)
        times = log.times(lo, hi).astype(np.float64)
        srcs = log.source_indices(lo, hi)
        texts = log.texts(lo, hi)
        spec = self.ctx.manager.specs.get(src) if sess.kind == "live" else None
        baud, bpc = (spec.uart().baudrate, spec.uart().bits_per_char) if spec is not None and spec.kind == "uart" and not spec.simulated else (115200, 10.0)
        sel = srcs == idx
        if not sel.any():
            return
        t0 = (times[sel] + off) / 1e9
        dur = np.array([(len(texts[i]) + 2) for i in np.flatnonzero(sel)], dtype=np.float64) * bpc / baud
        t1 = t0 + np.maximum(dur, 1e-4)
        x = np.empty(len(t0) * 4)
        y = np.empty(len(t0) * 4)
        x[0::4], x[1::4], x[2::4], x[3::4] = t0, t0, t1, t1
        y[0::4], y[1::4], y[2::4], y[3::4] = base, base + 0.7, base + 0.7, base
        self._add(pg.PlotCurveItem(x, y, pen=pg.mkPen(col, width=1.6)))

    # -------------------------------------------------------------- persistence
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg["lanes"] = [dict(l) for l in self.lanes if l["session"] == "live"]
        cfg["auto_lanes"] = self._auto_lanes
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        if "lanes" in cfg:
            self._auto_lanes = bool(cfg.get("auto_lanes", False))
            self.lanes = [dict(l) for l in cfg["lanes"]]
            self._last_sig = None
