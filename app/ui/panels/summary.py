"""Device Statistics and Time Selection panels (compact read-outs for the selected window)."""
from __future__ import annotations

import time
from typing import Dict, Optional, Tuple

from PyQt6 import QtCore, QtWidgets

from ...analysis.segments import segment_activity
from ...core.clock import wall_text as clock_wall_text
from ...core.units import format_quantity, uc_to_uah, uj_to_uwh
from ..chartkit import fill_device_menu, format_value
from ..context import AppContext, SourceRef
from ..theme import BORDER, GREEN, ORANGE
from ..widgets import hline
from ..workers import run_task
from .base import Panel

Qt = QtCore.Qt


def fmt_duration(s: float) -> str:
    if s >= 3600:
        return f"{s / 3600:.3g} h"
    if s >= 120:
        return f"{s / 60:.3g} min"
    if s >= 1:
        return f"{s:.3f} s"
    return format_quantity(s, "s", 4)


def wall_text(sess, t_ns: float, digits: int = 3) -> str:
    return clock_wall_text(sess.clock.to_wall_ns(int(t_ns)) / 1e9, "%H:%M:%S", digits) or "--"


class DevicePanel(Panel):
    """Panel bound to one device - a PPK2 / Arc or a bench instrument (multimeter, supply ...) - and the current analysis window.
    For an instrument it reads one of its channels (chosen in the card menu; the first until then)."""

    has_header = False
    title_kind = "Statistics"                # the title reads "<device> - <title_kind>"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ref: Optional[SourceRef] = None
        self.pinned = False                 # a card that belongs to one device ignores the sidebar's focus changes
        self.channel = ""                   # an instrument's channel ("" = its first)
        self._tick = 0
        self._last_key = None
        self.combo = QtWidgets.QComboBox(self)               # the list of devices (chosen in the card's menu; the title names it)
        self.combo.hide()
        self.combo.currentIndexChanged.connect(self._combo_changed)
        ctx.focus_source_changed.connect(self._focus_changed)
        self._fill_combo()

    def _find_ref(self, ref) -> int:
        """Index of ``ref`` in the combo (Qt turns the stored tuples into lists, so findData cannot match them)."""
        want = tuple(ref)
        for i in range(self.combo.count()):
            d = self.combo.itemData(i)
            if d is not None and tuple(d) == want:
                return i
        return -1

    def _refs(self):
        return list(self.ctx.all_power_refs()) + list(self.ctx.all_series_refs())

    def _fill_combo(self) -> None:
        refs = self._refs()
        cur = self.ref
        self.combo.blockSignals(True)
        self.combo.clear()
        for r in refs:
            self.combo.addItem(self.ctx.source_name(r), r)
        i = self._find_ref(cur) if cur in refs else (self._find_ref(("live", self.ctx.focus_source)) if self.ctx.focus_source else 0)
        if i < 0:
            i = 0
        self.combo.setCurrentIndex(max(0, i))
        self.combo.blockSignals(False)
        d = self.combo.currentData() if refs else None
        self.ref = tuple(d) if d else None
        self.auto_title(self.title_kind, self.combo.currentText())

    def _combo_changed(self) -> None:
        d = self.combo.currentData()
        new = tuple(d) if d else None
        if new != self.ref:
            self.channel = ""
        self.ref = new
        self._mode_changed()
        self.auto_title(self.title_kind, self.combo.currentText())
        self._last_key = None

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu chooses which device (or recording) this card shows."""
        refs = [tuple(self.combo.itemData(i)) for i in range(self.combo.count()) if self.combo.itemData(i) is not None]
        fill_device_menu(menu.addMenu("Device"), refs, self.ref, self.ctx.source_name,
                         lambda r: self.combo.setCurrentIndex(self._find_ref(r)), "(no power sources or instruments yet)")
        st = self.series()
        if st is not None and len(st.channels) > 1:
            sub = menu.addMenu("Channel")
            for c in st.channels:
                a = sub.addAction(f"{c.name} [{c.unit}]" if c.unit else c.name)
                a.setCheckable(True)
                a.setChecked(c.name == self.channel_name(st))
                a.triggered.connect(lambda _=False, n=c.name: self.set_channel(n))

    # -- an instrument instead of a PPK2
    def series(self):
        """The instrument's stream when the card shows one (None: a PPK2 / Arc or nothing)."""
        return self.ctx.series(self.ref) if self.ref and self.ref in self.ctx.all_series_refs() else None

    def channel_name(self, st) -> str:
        names = [c.name for c in st.channels]
        return self.channel if self.channel in names else (names[0] if names else "")

    def channel_index(self, st) -> int:
        names = [c.name for c in st.channels]
        return names.index(self.channel_name(st)) if names else -1

    def set_channel(self, name: str) -> None:
        self.channel = name
        self._last_key = None

    def _mode_changed(self) -> None:
        """Hook: the card now shows a PPK2 or an instrument (show / hide what only one of them has)."""

    def series_stats(self):
        """``(stats, unit, duration_s, series, t0_ns, t1_ns, selection)`` of the instrument's channel over the analysis window, or None."""
        sel, st = self.ctx.selection, self.series()
        if sel is None or st is None or self.channel_index(st) < 0:
            return None
        t0, t1 = self.ctx.session_ns(self.ref[0], sel.t0_s), self.ctx.session_ns(self.ref[0], sel.t1_s)
        ci = self.channel_index(st)
        s = st.stats(int(t0), int(t1), ci)
        tr = st.time_range()
        unit = st.channels_at(int(min(t1, tr[1])) if tr else 0)[ci].unit if tr else st.channels[ci].unit
        return s, unit, max(0.0, (t1 - t0) / 1e9), st, t0, t1, sel

    def _focus_changed(self, source_id: str) -> None:
        if self.pinned:
            return
        i = self._find_ref(("live", source_id))
        if i >= 0:
            self.combo.setCurrentIndex(i)

    def on_sessions_changed(self) -> None:
        self._fill_combo()
        self._last_key = None

    def window(self):
        """(stream, t0_ns, t1_ns, selection) for the current analysis window, or None."""
        sel = self.ctx.selection
        st = self.ctx.stream(self.ref) if self.ref else None
        if sel is None or st is None:
            return None
        return st, self.ctx.session_ns(self.ref[0], sel.t0_s), self.ctx.session_ns(self.ref[0], sel.t1_s), sel

    def voltage(self, stream) -> Tuple[float, str]:
        if stream.voltage_mv:
            return float(stream.voltage_mv), str(stream.voltage_basis)
        return float(self.ctx.settings.prefs.get("assumed_voltage_mv", 3300)), "assumed"

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg["device"] = list(self.ref) if self.ref else None
        cfg["pinned"] = self.pinned
        cfg["channel"] = self.channel
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        d = cfg.get("device")
        if d and self._find_ref(d) >= 0:
            self.combo.setCurrentIndex(self._find_ref(d))
        self.pinned = bool(cfg.get("pinned", False))
        self.channel = str(cfg.get("channel") or "")
        self._mode_changed()
        self.auto_title(self.title_kind, self.combo.currentText())

    def cleanup(self) -> None:
        super().cleanup()
        try:
            self.ctx.focus_source_changed.disconnect(self._focus_changed)
        except (TypeError, RuntimeError):
            pass


class _Row(QtWidgets.QWidget):
    def __init__(self, label: str, tip: str = "") -> None:
        super().__init__()
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.name = QtWidgets.QLabel(label)
        self.name.setProperty("dim", True)
        self.value = QtWidgets.QLabel("—")
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.name, 1)
        lay.addWidget(self.value)
        if tip:
            self.setToolTip(tip)


class StatsPanel(DevicePanel):
    panel_type = "stats"
    default_title = "Device Statistics"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        body = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(body)
        lay.setContentsMargins(12, 4, 12, 6)
        lay.setSpacing(2)
        self.rows: Dict[str, _Row] = {}
        for key, label, tip in (
                ("avg", "Average", "measured: mean of every sample in the window"),
                ("min", "Min", "measured"), ("max", "Max", "measured"),
                ("std", "Std Dev", "measured: population standard deviation"),
                ("charge", "Charge", "computed: mean current × time"),
                ("energy", "Energy", "estimated: charge × supply voltage")):
            r = _Row(label, tip)
            self.rows[key] = r
            lay.addWidget(r)
        lay.addSpacing(6)
        sep = hline()
        lay.addWidget(sep)
        hdr = QtWidgets.QLabel("Current States")
        hdr.setProperty("title", True)
        lay.addWidget(hdr)
        self.sleep_row = _States("Sleep (avg)", GREEN)
        self.active_row = _States("Active (avg)", ORANGE)
        lay.addWidget(self.sleep_row)
        lay.addWidget(self.active_row)
        self.note = QtWidgets.QLabel("")
        self.note.setProperty("dim", True)
        self.note.setWordWrap(True)
        lay.addWidget(self.note)
        lay.addStretch(1)
        self._power_only = (sep, hdr, self.sleep_row, self.active_row)      # (what only a PPK2 / Arc has: sleep and active states)
        self._root.addWidget(self.scroll_body(body), 1)
        self._task = None
        self._states_key = None
        self._states_t = 0.0
        self._states = None

    def _mode_changed(self) -> None:
        inst = self.series() is not None
        for w in self._power_only:
            w.setVisible(not inst)
        self.rows["charge"].setVisible(True)
        self.rows["energy"].setVisible(not inst)
        self.note.setText("")
        self._last_key = None

    def _refresh_series(self) -> None:
        got = self.series_stats()
        if got is None:
            return
        s, unit, dur, st, t0, t1, sel = got
        key = (self.ref, self.channel, round(t0, -3), round(t1, -3), st.version // 30)
        if key == self._last_key:
            return
        self._last_key = key
        if s is None:
            return
        for k, v in (("avg", s.mean), ("min", s.min), ("max", s.max), ("std", s.std)):
            self.rows[k].value.setText(format_value(v, unit))
        if unit == "A":                                           # a current: the charge is the mean times the time
            self.rows["charge"].setVisible(True)
            self.rows["charge"].name.setText(f"Charge ({fmt_duration(dur)})")
            self.rows["charge"].value.setText(format_quantity(uc_to_uah(s.mean * dur * 1e6), "uAh", 3))
        else:
            self.rows["charge"].setVisible(False)
        self.note.setText(f"{self.channel_name(st)} · {s.n:,} readings")

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % 8 or not self.isVisible():
            return
        if self.ctx.display_paused and self.ref and self.ref[0] == "live":
            return
        if self.series() is not None:
            self._refresh_series()
            return
        w = self.window()
        if w is None:
            return
        stream, t0, t1, sel = w
        key = (self.ref, round(t0, -3), round(t1, -3), stream.version // 30)
        if key == self._last_key:
            return
        self._last_key = key
        st = stream.stats(t0, t1)
        if st is None or st.n_valid == 0:
            return
        dur = fmt_duration(st.duration_s)
        v_mv, basis = self.voltage(stream)
        energy_uwh = uj_to_uwh(st.charge_uc * v_mv / 1000.0)
        self.rows["avg"].value.setText(format_quantity(st.mean_ua, "uA", 3))
        self.rows["min"].value.setText(format_quantity(st.min_ua, "uA", 3))
        self.rows["max"].value.setText(format_quantity(st.max_ua, "uA", 3))
        self.rows["std"].value.setText(format_quantity(st.std_ua, "uA", 3))
        self.rows["charge"].name.setText(f"Charge ({dur})")
        self.rows["charge"].value.setText(format_quantity(uc_to_uah(st.charge_uc), "uAh", 3))
        self.rows["energy"].name.setText(f"Energy ({v_mv / 1000:g} V{' assumed' if basis == 'assumed' else ''})")
        self.rows["energy"].value.setText(format_quantity(energy_uwh, "uWh", 3))
        self.rows["energy"].setToolTip(f"estimated: charge × {v_mv:.0f} mV ({basis})")
        self.note.setText("" if not st.n_lost else f"{st.n_lost:,} lost sample(s) excluded")
        self._maybe_states(stream, t0, t1)

    def _maybe_states(self, stream, t0: float, t1: float) -> None:
        now = time.time()
        if self._task is not None or now - self._states_t < 2.5:
            return
        self._states_t = now
        ref = self.ref

        def work(cancel, prog):
            return segment_activity(stream, t0, t1, cancel=cancel)

        def done(res):
            self._task = None
            if ref != self.ref:
                return
            self._show_states(res)

        self._task = run_task(work, on_done=done, on_fail=lambda e: setattr(self, "_task", None))

    def _show_states(self, res) -> None:
        if res is None or not res.clear_separation:
            self.sleep_row.set("—", "")
            self.active_row.set("—", "")
            self.sleep_row.setToolTip("No clear sleep/active separation in this window (single current level)")
            return
        q = dict(res.summary())
        s_t = q["Sleep time"].value if "Sleep time" in q else 0.0
        a_t = q["Active time"].value if "Active time" in q else 0.0
        tot = max(s_t + a_t, 1e-12)
        self.sleep_row.set(format_quantity(q["Sleep current (mean)"].value, "uA", 3) if "Sleep current (mean)" in q else "—",
                           f"{100 * s_t / tot:.1f}%")
        self.active_row.set(format_quantity(q["Active current (mean)"].value, "uA", 3) if "Active current (mean)" in q else "—",
                            f"{100 * a_t / tot:.1f}%")
        tip = (f"estimated: classification threshold {res.threshold_ua:.3g} µA (automatic); values are exact statistics "
               f"of the samples classified as sleep / active")
        self.sleep_row.setToolTip(tip)
        self.active_row.setToolTip(tip)


class _States(QtWidgets.QWidget):
    def __init__(self, label: str, color: str) -> None:
        super().__init__()
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        dot = QtWidgets.QLabel("●")
        dot.setStyleSheet(f"color:{color}; font-size:10pt;")
        self.name = QtWidgets.QLabel(label)
        self.name.setProperty("dim", True)
        self.val = QtWidgets.QLabel("—")
        self.val.setStyleSheet(f"color:{color};")
        self.pct = QtWidgets.QLabel("")
        self.pct.setMinimumWidth(52)
        self.pct.setAlignment(Qt.AlignmentFlag.AlignRight)
        for w, st in ((dot, 0), (self.name, 1), (self.val, 0), (self.pct, 0)):
            lay.addWidget(w, st)

    def set(self, value: str, pct: str) -> None:
        self.val.setText(value)
        self.pct.setText(pct)


class TimeSelectionPanel(DevicePanel):
    panel_type = "timesel"
    default_title = "Time Selection"
    title_kind = "Time Selection"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        body = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(body)
        lay.setContentsMargins(12, 6, 12, 8)
        row = QtWidgets.QHBoxLayout()
        self.range_lbl = QtWidgets.QLabel("—")
        self.range_lbl.setWordWrap(True)
        self.range_lbl.setStyleSheet(f"background:#0a1429; border:1px solid {BORDER}; border-radius:5px; padding:5px 8px;")
        self.dur_lbl = QtWidgets.QLabel("")
        self.dur_lbl.setProperty("dim", True)
        row.addWidget(self.range_lbl, 1)
        row.addWidget(self.dur_lbl)
        lay.addLayout(row)
        grid = QtWidgets.QHBoxLayout()
        self.cells: Dict[str, QtWidgets.QLabel] = {}
        self.caps: Dict[str, QtWidgets.QLabel] = {}
        for key, cap in (("avg", "Avg Current"), ("charge", "Charge"), ("energy", "Energy")):
            col = QtWidgets.QVBoxLayout()
            c = QtWidgets.QLabel(cap)
            c.setProperty("dim", True)
            v = QtWidgets.QLabel("—")
            v.setStyleSheet("font-size:12pt;")
            col.addWidget(c)
            col.addWidget(v)
            grid.addLayout(col, 1)
            self.cells[key], self.caps[key] = v, c
        lay.addLayout(grid)
        lay.addStretch(1)
        self._root.addWidget(self.scroll_body(body), 1)
        self.header.setVisible(False)

    def _mode_changed(self) -> None:
        inst = self.series() is not None
        for key, power, instrument in (("avg", "Avg Current", "Mean"), ("charge", "Charge", "Min"), ("energy", "Energy", "Max")):
            self.caps[key].setText(instrument if inst else power)
        self._last_key = None

    def _refresh_series(self) -> None:
        got = self.series_stats()
        if got is None:
            return
        s, unit, dur, st, t0, t1, sel = got
        key = (self.ref, self.channel, round(t0, -3), round(t1, -3), sel.explicit, st.version // 30 if not sel.explicit else 0)
        if key == self._last_key:
            return
        self._last_key = key
        sess = self.ctx.session(self.ref[0])
        self.range_lbl.setText(f"{wall_text(sess, t0)}  -  {wall_text(sess, t1)}")
        self.range_lbl.setToolTip("The selected interval" if sel.explicit else
                                  "Showing the visible range - Shift+drag on a chart to select an interval")
        self.dur_lbl.setText(fmt_duration(dur))
        for k, v in (("avg", None if s is None else s.mean), ("charge", None if s is None else s.min), ("energy", None if s is None else s.max)):
            self.cells[k].setText("—" if v is None else format_value(v, unit))
            self.cells[k].setToolTip(f"{self.channel_name(st)}: measured")

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % 6 or not self.isVisible():
            return
        if self.series() is not None:
            self._refresh_series()
            return
        w = self.window()
        if w is None:
            return
        stream, t0, t1, sel = w
        key = (self.ref, round(t0, -3), round(t1, -3), sel.explicit, stream.version // 30 if not sel.explicit else 0)
        if key == self._last_key:
            return
        self._last_key = key
        sess = self.ctx.session(self.ref[0])
        st = stream.stats(t0, t1)
        self.range_lbl.setText(f"{wall_text(sess, t0)}  -  {wall_text(sess, t1)}")
        self.range_lbl.setToolTip("The selected interval" if sel.explicit else
                                  "Showing the visible range - Shift+drag on a chart to select an interval")
        if st is None or st.n_valid == 0:
            return
        v_mv, basis = self.voltage(stream)
        self.dur_lbl.setText(fmt_duration(st.duration_s))
        self.cells["avg"].setText(format_quantity(st.mean_ua, "uA", 3))
        self.cells["charge"].setText(format_quantity(uc_to_uah(st.charge_uc), "uAh", 3))
        self.caps["energy"].setText(f"Energy ({v_mv / 1000:g} V{' assumed' if basis == 'assumed' else ''})")
        self.cells["energy"].setText(format_quantity(uj_to_uwh(st.charge_uc * v_mv / 1000.0), "uWh", 3))
        self.cells["avg"].setToolTip("measured")
        self.cells["charge"].setToolTip("computed: mean current × valid sample time")
        self.cells["energy"].setToolTip(f"estimated: charge × {v_mv:.0f} mV ({basis})")
