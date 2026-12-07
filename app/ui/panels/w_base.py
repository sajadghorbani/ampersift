"""The widget library's base: a card that shows some of the application's *channels* (see ``ui/channels.py``).

A widget panel picks its channels in the card's ``⋮`` menu (Channels ▸ grouped by device; Window ▸ how much of the recent past), keeps
the choice in the saved layout and, until a choice is made, shows the first channels there are (those of the focused device first).
Subclasses build their view in ``build()`` and fill it in ``update_view()``, which runs about ten times a second while the card is
visible; ``fill_extra_menu`` adds their own options and ``options`` (a plain dict) is saved with the layout.
"""
from __future__ import annotations

import math
import time
import zlib
from typing import Dict, List, Optional, Tuple

from PyQt6 import QtCore, QtWidgets

from ..channels import WIDGET_COLORS, ChannelData, default_keys, list_channels, resolve
from ..context import AppContext
from ..theme import BORDER, PANEL_ALT, TEXT_DIM
from .base import Panel

Qt = QtCore.Qt
WINDOWS = (2.0, 5.0, 10.0, 30.0, 60.0, 300.0, 900.0)
TILE_QSS = f"background:{PANEL_ALT}; border:1px solid {BORDER}; border-radius:9px;"


def fmt_window(seconds: float) -> str:
    return f"{seconds:g} s" if seconds < 60 else f"{seconds / 60:g} min"


def channel_color(index: int) -> str:
    return WIDGET_COLORS[index % len(WIDGET_COLORS)]


class ChannelPanel(Panel):
    """A card of the widget library."""

    panel_type = "widget"
    has_header = False
    refresh_div = 4                 # refresh() is called at the UI rate (about 30 Hz): redraw every fourth call (7 Hz);
                                    # the cards that are heavier or that nobody reads that fast set more
    default_count = 4               # channels shown before the user chose
    max_channels = 12
    single = False                  # True: the card shows one channel (a spectrum); choosing another replaces it
    default_window = 10.0
    default_options: Dict = {}
    empty_text = "No data yet - connect a PPK2, an instrument or a UART"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.keys: Optional[List[str]] = None            # None: the defaults
        self.window_s = float(self.default_window)
        self.options: Dict = dict(self.default_options)
        self._tick = zlib.crc32(self.panel_id.encode()) % self.refresh_div      # (cards do not all redraw on the same tick)
        self._chans: List[ChannelData] = []
        self._defaults: List[str] = []
        self._defaults_at = 0.0
        self.content = self.build()
        self.empty_lbl = QtWidgets.QLabel(self.empty_text)
        self.empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_lbl.setProperty("dim", True)
        self.empty_lbl.setWordWrap(True)
        self._root.addWidget(self.content, 1)
        self._root.addWidget(self.empty_lbl, 1)
        self.empty_lbl.setVisible(False)
        ctx.sources_changed.connect(self._sources_changed)
        ctx.sessions_changed.connect(self._sources_changed)

    # ----------------------------------------------------------------------------------------------- to override
    def build(self) -> QtWidgets.QWidget:
        raise NotImplementedError

    def update_view(self, chans: List[ChannelData]) -> None:
        raise NotImplementedError

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's own options (style, scale, ...) in the ``⋮`` menu."""

    def options_changed(self) -> None:
        """A menu option changed: redraw."""
        self.update_now()

    # ------------------------------------------------------------------------------------------------ channels
    def _sources_changed(self) -> None:
        self._defaults_at = 0.0
        self.update_now()

    def current_keys(self) -> List[str]:
        if self.keys is not None:
            return list(self.keys)
        now = time.monotonic()
        if now - self._defaults_at > 1.0 or not self._defaults:
            self._defaults = default_keys(self.ctx, 1 if self.single else self.default_count)
            self._defaults_at = now
        return list(self._defaults)

    def channels(self) -> List[ChannelData]:
        out = []
        for k in self.current_keys()[: 1 if self.single else self.max_channels]:
            d = resolve(self.ctx, k)
            if d is not None:
                out.append(d)
        return out

    def set_keys(self, keys: Optional[List[str]]) -> None:
        self.keys = None if keys is None else list(keys)
        self.update_now()

    def toggle_key(self, key: str, on: bool) -> None:
        cur = self.current_keys()
        if self.single:
            cur = [key] if on else cur
        elif on and key not in cur:
            cur.append(key)
        elif not on and key in cur:
            cur.remove(key)
        self.set_keys(cur[: self.max_channels])

    def set_window(self, seconds: float) -> None:
        self.window_s = float(seconds)
        self.update_now()

    def set_option(self, name: str, value) -> None:
        self.options[name] = value
        self.options_changed()

    # ------------------------------------------------------------------------------------------------ the menu
    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        sub = menu.addMenu("Channels" if not self.single else "Channel")
        infos = list_channels(self.ctx)
        chosen = set(self.current_keys())
        if not infos:
            sub.addAction("(no channels yet)").setEnabled(False)
        last = None
        for ci in infos:
            if ci.source != last:
                if last is not None:
                    sub.addSeparator()
                sub.addSection(ci.source_name)
                last = ci.source
            act = sub.addAction(f"{ci.name} [{ci.unit}]" if ci.unit else ci.name)
            act.setCheckable(True)
            act.setChecked(ci.key in chosen)
            act.triggered.connect(lambda checked, k=ci.key: self.toggle_key(k, bool(checked)))
        if self.keys is not None:
            sub.addSeparator()
            sub.addAction("Use the first channels", lambda: self.set_keys(None))
        win = menu.addMenu("Window")
        for w in WINDOWS:
            act = win.addAction(fmt_window(w))
            act.setCheckable(True)
            act.setChecked(abs(w - self.window_s) < 1e-9)
            act.triggered.connect(lambda _=False, v=w: self.set_window(v))
        self.fill_extra_menu(menu)

    # ---------------------------------------------------------------------------------------------- refreshing
    def update_now(self) -> None:
        """Redraw now (a choice was made), whatever the refresh rate."""
        self._redraw()

    def _redraw(self) -> None:
        self.ctx.uart_fields.update()
        chans = self.channels()
        self._chans = chans
        if chans:
            try:
                self.update_view(chans)
                self.empty_lbl.setText(self.empty_text)
            except Exception as exc:                                 # a card that cannot draw says why instead of failing 7 times a second
                self.empty_lbl.setText(f"This card could not draw its data:\n{type(exc).__name__}: {exc}")
                chans = []
        self.empty_lbl.setVisible(not chans)
        self.content.setVisible(bool(chans))

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % self.refresh_div or not self.isVisible() or self.ctx.display_paused:
            return
        self._redraw()

    # -------------------------------------------------------------------------------------------------- config
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(keys=self.keys, window_s=self.window_s, options=dict(self.options))
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        keys = cfg.get("keys")
        self.keys = None if keys is None else [str(k) for k in keys]
        if cfg.get("window_s"):
            self.window_s = float(cfg["window_s"])
        self.options.update(cfg.get("options") or {})
        self.update_now()

    def cleanup(self) -> None:
        super().cleanup()
        for sig, slot in ((self.ctx.sources_changed, self._sources_changed), (self.ctx.sessions_changed, self._sources_changed)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass


def dot(color: str, size: int = 10) -> QtWidgets.QLabel:
    """A small round colour dot (legends, status rows)."""
    lbl = QtWidgets.QLabel()
    lbl.setFixedSize(size, size)
    lbl.setStyleSheet(f"background:{color}; border-radius:{size // 2}px; border:none;")
    return lbl


def tile_label(text: str, size: int = 12, color: str = TEXT_DIM, bold: bool = False) -> QtWidgets.QLabel:
    lbl = QtWidgets.QLabel(text)
    lbl.setStyleSheet(f"color:{color}; font-size:{size}px; {'font-weight:700;' if bold else ''} background:transparent; border:none;")
    return lbl


# ------------------------------------------------------------------------------------------------------------ ranges
def nice_range(vmin: float, vmax: float, zero_below: float = 0.35) -> Tuple[float, float]:
    """A round axis range around ``vmin`` .. ``vmax`` (1-2-5 steps); a range that starts near zero starts at zero."""
    if not (math.isfinite(vmin) and math.isfinite(vmax)):
        return 0.0, 1.0
    if vmax <= vmin:
        pad = abs(vmax) * 0.1 or 1.0
        vmin, vmax = (0.0, 1.0) if vmax == 0 else (vmin - pad, vmax + pad)              # a flat zero: 0 .. 1 (not -1 .. 1)
    if vmin >= 0 and vmin <= zero_below * vmax:
        vmin = 0.0
    span = vmax - vmin
    mag = 10 ** math.floor(math.log10(span / 4.0))
    step = next(m * mag for m in (1, 2, 5, 10) if m * mag >= span / 4.0)
    return math.floor(vmin / step + 1e-9) * step, math.ceil(vmax / step - 1e-9) * step


class RangeTracker:
    """The display range of each channel of a gauge, bar or meter: it follows what was seen (round numbers) and only widens,
    so a needle does not jump when the range changes; a fixed range (percent) is used as it is."""

    def __init__(self) -> None:
        self._r: Dict[str, Tuple[float, float]] = {}

    def reset(self) -> None:
        self._r.clear()

    def get(self, key: str, unit: str, lo: float, hi: float) -> Tuple[float, float]:
        if unit == "%":
            return 0.0, 100.0
        if not (math.isfinite(lo) and math.isfinite(hi)):
            return self._r.get(key, (0.0, 1.0))
        nlo, nhi = nice_range(lo, hi)
        old = self._r.get(key)
        if old is not None:
            nlo, nhi = min(old[0], nlo), max(old[1], nhi)
        self._r[key] = (nlo, nhi)
        return nlo, nhi
