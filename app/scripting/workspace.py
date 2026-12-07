"""Workspace: the tabs and cards of the application window - open a ready-made tab, add a card, take a picture.

These calls need the application window (they raise ``ScriptError`` without one) and run on the GUI thread. Tabs are named; a card has an
``id`` (see ``panels``) and a type from ``panel_types()``. ``presets()`` lists the ready-made tab layouts.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from .paths import writing
from .runtime import ScriptError, current_host


@dataclass(frozen=True)
class PanelInfo:
    """A card: ``id``, ``type`` (a key of ``panel_types()``), ``title`` and the ``tab`` it is in."""
    id: str
    type: str
    title: str
    tab: str


def _window() -> tuple:
    host = current_host()
    win = host.window
    if win is None:
        raise ScriptError("There is no application window: the workspace calls work when the script runs inside the application.")
    return host, win


def _find_tab(win, tab):
    tabs = win.tabs.tabs()
    if tab is None:
        cur = win.tabs.current_tab()
        if cur is None:
            raise ScriptError("there is no tab")
        return cur
    if isinstance(tab, int):
        if not 0 <= tab < len(tabs):
            raise ScriptError(f"there is no tab number {tab} ({len(tabs)} tabs)")
        return tabs[tab]
    for t in tabs:
        if t.name == tab:
            return t
    raise ScriptError(f"there is no tab named {tab!r}; the tabs are {', '.join(repr(t.name) for t in tabs)}")


def tabs() -> List[str]:
    """The names of the open tabs, left to right."""
    host, win = _window()
    return host.call_gui(lambda: [t.name for t in win.tabs.tabs()])


def current_tab() -> str:
    host, win = _window()
    return host.call_gui(lambda: _find_tab(win, None).name)


def presets() -> Dict[str, str]:
    """The ready-made tab layouts: ``{key: description}`` (``open_tab`` and ``new_tab`` take the key)."""
    from ..ui.workspace import PRESETS
    return dict(PRESETS)


def panel_types() -> Dict[str, str]:
    """The kinds of card ``add_panel`` can make: ``{type: title}``."""
    from ..ui.workspace import PANEL_TYPES
    return {k: v[0] for k, v in PANEL_TYPES.items()}


def _check_preset(key: str) -> str:
    from ..ui.workspace import PRESET_ALIASES, PRESETS
    key = PRESET_ALIASES.get(key, key)
    if key not in PRESETS:
        raise ScriptError(f"unknown layout {key!r}; the layouts are {', '.join(PRESETS)}")
    return key


def open_tab(preset: str, arg: Optional[str] = None) -> str:
    """Show the ready-made tab ``preset`` (``"dashboard"``, ``"sweep"``, ``"scope"``, ``"scripts"`` ...): the open one, or a new one.
    ``arg`` is the source id for a tab of one device (``"device"``, ``"scope"``). Returns the tab's name."""
    host, win = _window()
    key = _check_preset(preset)
    return host.call_gui(lambda: win.tabs.open_preset(key, arg).name)


def new_tab(name: str = "", preset: str = "empty") -> str:
    """A new tab with a layout (default empty). Returns its name."""
    host, win = _window()
    key = _check_preset(preset)
    return host.call_gui(lambda: win.tabs.new_tab(name, key).name)


def tab(name: str = "", preset: str = "empty") -> str:
    """The tab called ``name`` - made, with the layout ``preset`` (default empty) and shown, when there is none; an existing one is left
    where it is (``select_tab`` shows it). ``""`` is the current tab (the one the script runs in). The way for a script to keep its
    cards in a tab of its own, run after run; returns the name."""
    host, win = _window()
    key = _check_preset(preset)

    def get() -> str:
        if not name:
            return _find_tab(win, None).name
        found = next((t for t in win.tabs.tabs() if t.name == name), None)
        return found.name if found is not None else win.tabs.new_tab(name, key).name
    return host.call_gui(get)


def select_tab(tab) -> None:
    """Show a tab (its name or position)."""
    host, win = _window()
    host.call_gui(lambda: win.tabs.show_tab(_find_tab(win, tab)))


def standalone(tab=None, on: bool = True) -> bool:
    """Make a tab (its name or position; default the current one) a window of its own - the tab menu's *Standalone* - or, with ``on=False``,
    put it back among the tabs of the main window. Returns whether the tab is a standalone window afterwards (False too when the request
    could not be met: at least one tab stays in the main window)."""
    host, win = _window()

    def run() -> bool:
        t = _find_tab(win, tab)
        if on and not win.tabs.is_standalone(t):
            win.tabs.make_standalone(t)
        elif not on and win.tabs.is_standalone(t):
            win.tabs.dock_back(t)
        return win.tabs.is_standalone(t)
    return host.call_gui(run)


def hide_to_tray() -> bool:
    """Hide the main window to the system tray, as the header's tray button does (standalone tab windows stay where they are); the acquisition
    and the script go on. Returns whether it went to the tray (False: no tray on this desktop, the window was only minimized)."""
    host, win = _window()
    return bool(host.call_gui(win.hide_to_tray))


def show_window() -> None:
    """Bring the window back from the system tray."""
    host, win = _window()
    host.call_gui(win.restore_from_tray)


def close_tab(tab) -> None:
    """Close a tab (its name or position); the last tab is only emptied."""
    host, win = _window()
    host.call_gui(lambda: win.tabs.close_tab_widget(_find_tab(win, tab)))


def _info(tab, panel) -> PanelInfo:
    return PanelInfo(panel.panel_id, panel.panel_type, panel.title, tab.name)


def panels(tab=None) -> List[PanelInfo]:
    """The cards of a tab (default the current one)."""
    host, win = _window()
    return host.call_gui(lambda: [_info(t, p) for t in [_find_tab(win, tab)] for p in t.panels()])


def _add_or_reuse(panel_type: str, tab, config: dict, reuse: bool) -> tuple:
    """``(PanelInfo, created)``: a new card of ``panel_type``, or - with ``reuse`` - the card of that type and title the tab already has,
    its options replaced by those in ``config`` (the others stay as they are)."""
    host, win = _window()
    from ..ui.workspace import PANEL_ALIASES, PANEL_TYPES
    ptype = PANEL_ALIASES.get(panel_type, panel_type)
    if ptype not in PANEL_TYPES:
        raise ScriptError(f"unknown card type {panel_type!r}; the types are {', '.join(PANEL_TYPES)}")

    def run():
        t = _find_tab(win, tab)
        if not reuse:
            return _info(t, win._add_panel(ptype, config, t)), True
        # A card is told by its type and the name the script gave it (the title it asked for): the card's tag, kept when the script
        # (or the user) changes the title shown; a card made without a tag is taken by its title.
        name = str(config.get("title") or PANEL_TYPES[ptype][1].default_title)
        card = next((p for p in t.panels() if p.panel_type == ptype and (p.script_tag == name or (not p.script_tag and p.title == name))),
                    None)
        if card is not None:
            card.apply_config({**card.to_config(), **config, "script_tag": name})
            return _info(t, card), False
        return _info(t, win._add_panel(ptype, {**config, "script_tag": name}, t)), True
    return host.call_gui(run)


def add_panel(panel_type: str, tab=None, **config) -> PanelInfo:
    """Add a card of ``panel_type`` (see ``panel_types``) to a tab (default the current one); the keywords are its saved options
    (``title=``, ``source=`` ...: what ``to_config`` of the card holds). Returns its ``PanelInfo``. Every call adds a card - a script
    that runs again and again wants ``panel`` instead."""
    return _add_or_reuse(panel_type, tab, config, False)[0]


def panel(panel_type: str, tab=None, **config) -> PanelInfo:
    """The card of ``panel_type`` named ``title=`` (default: the type's own title) in a tab (default the current one): the card already
    there when there is one - its options replaced by the keywords given, the rest left as the user set it - else a new card, as
    ``add_panel`` makes it. The name is remembered in the card (and saved with it), so the card is found again after the script, or the
    user, changed the title it shows. What a script that runs again and again uses, so its cards are not added once more at every run."""
    return _add_or_reuse(panel_type, tab, config, True)[0]


def _card_key(t, key, strict: bool = True) -> Optional[str]:
    """The id of the card of tab ``t`` that ``key`` (an id, the name a script gave it, a title, the type of the only card of that type, or a
    ``PanelInfo``) stands for; None - not an error - when there is none and not ``strict``."""
    key = getattr(key, "id", key)
    cards = t.panels()
    for match in (lambda p: p.panel_id == key, lambda p: p.script_tag == key, lambda p: p.title == key, lambda p: p.panel_type == key):
        found = [p for p in cards if match(p)]
        if len(found) == 1:
            return found[0].panel_id
        if len(found) > 1:
            raise ScriptError(f"{len(found)} cards of the tab {t.name!r} are called {key!r}: use their ids (workspace.panels())")
    if not strict:
        return None
    raise ScriptError(f"the tab {t.name!r} has no card {key!r}; its cards are {', '.join(repr(p.title) for p in cards)}")


def layout(tab=None) -> Dict[str, tuple]:
    """Where the cards of a tab sit: ``{card title: (left, top, width, height)}`` as shares (0 to 1) of the area they fill together, the form
    ``arrange`` takes. A tab that is not shown is shown for the measuring and the one that was shown comes back. Empty when there is nothing
    to measure (no cards, or minimised / floating ones)."""
    host, win = _window()

    def measure() -> Dict[str, tuple]:
        t = _find_tab(win, tab)
        rects = win.tabs.layout_rects(t)
        return {p.title: rects[p.panel_id] for p in t.panels() if p.panel_id in rects}
    return host.call_gui(measure)


def arrange(tab, layout: Dict[Any, Sequence[float]], missing: str = "error") -> None:
    """Place the cards of a tab: ``layout`` is ``{card: (left, top, width, height)}`` - a card by its title (or id) and its rectangle as shares
    (0 to 1) of the tab, so ``(0, 0, 1, 0.6)`` is the top 60 % over the full width. Cards side by side and above one another need rectangles
    that tile the tab with straight cuts - what ``layout()`` and the tab menu's *Export layout as script* give. A card that is not named goes in a
    row below. A card is found by its id, the name a script gave it, its title or - when the tab has one card of that type - its type
    (``"scripts"``: the Scripts editor, whose title changes with its file). ``missing="ignore"`` skips a card the tab does not have instead
    of raising ``ScriptError`` (what an exported layout uses for its Scripts card). The cards are docked again, nothing is destroyed."""
    host, win = _window()
    if missing not in ("error", "ignore"):
        raise ScriptError("missing is 'error' or 'ignore'")
    try:
        items = list(layout.items())
    except AttributeError:
        raise ScriptError("layout is a dict {card title: (left, top, width, height)}") from None

    def place() -> None:
        t = _find_tab(win, tab)
        rects = {}
        for key, rect in items:
            try:
                x, y, w, h = (float(v) for v in rect)
            except (TypeError, ValueError):
                raise ScriptError(f"the rectangle of {key!r} is (left, top, width, height) in 0..1, not {rect!r}") from None
            if w <= 0 or h <= 0 or min(x, y) < -0.01 or max(x + w, y + h) > 1.5:
                raise ScriptError(f"the rectangle of {key!r}, {rect!r}, is empty or outside the tab (0..1)")
            pid = _card_key(t, key, strict=missing == "error")
            if pid is not None:
                rects[pid] = (x, y, w, h)
        t.arrange_panels(rects)
    host.call_gui(place)


def layout_script(tab=None, path=None) -> str:
    """The source of a script that builds a tab again - its cards with their options, and ``arrange`` with where they sit - the same the tab
    menu's *Export layout as script...* writes. With ``path`` (the path rules of exports) it is also written to that file. Returns the text."""
    host, win = _window()
    text = host.call_gui(lambda: win.tabs.layout_script(_find_tab(win, tab)))
    if path is not None:
        with writing(path) as out:
            out.write_text(text, encoding="utf-8")
    return text


def layout_into(script: str, tab=None) -> str:
    """The text of ``script`` (Python source) with the arrangement ``tab`` (default the current one) has now written into the dict of its
    ``workspace.arrange`` call - what the Scripts card's *Layout > Save the tab's layout into this script* does. The cards the dict names keep
    their names, the others are added; a script without an ``arrange`` call gets one before its first loop (or at the end). Raises
    ``ScriptError`` when the tab has nothing to measure or the script has a syntax error. Nothing is written: ``layout_into_file`` does the file."""
    host, win = _window()

    def store() -> str:
        try:
            return win.tabs.store_layout(_find_tab(win, tab), script)[0]
        except ValueError as exc:
            raise ScriptError(str(exc)) from None
    return host.call_gui(store)


def layout_into_file(path, tab=None) -> str:
    """``layout_into`` for a script file: its text with the arrangement of ``tab`` (default the current one) written into it, saved in place (the
    path rules of ``open``: relative to the script's folder). Returns the new text."""
    from .paths import resolve_path
    src = resolve_path(path)
    try:
        text = src.read_text(encoding="utf-8")
    except OSError as exc:
        raise ScriptError(f"cannot read {src}: {exc.strerror or exc}") from None
    new = layout_into(text, tab)
    with writing(path) as out:
        out.write_text(new, encoding="utf-8", newline="\n")
    return new


def eye(scope, channel: str = "CH1", bit_rate: Optional[float] = None, tab=None, title: str = "Eye Diagram", ui: int = 2, persistence: int = 200,
        intensity: str = "sqrt", mask: str = "", mask_scale: float = 1.0) -> PanelInfo:
    """The live *Eye Diagram* card of an oscilloscope (a device, its name or id) in a tab (default the current one), found again - and given
    these options - at the next run (see ``panel``). ``channel`` carries the digital signal; ``bit_rate`` in bits per second is found from the
    edges when None; ``ui`` is the unit intervals drawn (1, 2 or 3); ``persistence`` the frames kept (0: all); ``intensity`` ``"sqrt"``,
    ``"linear"`` or ``"log"``; ``mask`` (``"hexagon"``, ``"diamond"``, ``"rectangle"`` or ``""`` for none) draws an eye mask over the eye and
    shows pass / fail and the margin, ``mask_scale`` is its size (1 = the preset's). ``eye_metrics`` reads what it measures."""
    from . import devices
    from ..analysis import eye_mask as _mask
    if mask and mask not in _mask.PRESETS:
        raise ScriptError(f"unknown eye mask {mask!r}; the masks are {', '.join(_mask.PRESETS)} (or '' for none)")
    if not float(mask_scale) > 0:
        raise ScriptError("mask_scale is a number above 0")
    dev = devices.device(scope, "scope")
    return panel("eye", tab=tab, title=title, source=dev.id, channel=str(channel), bit_rate=float(bit_rate or 0.0), ui_span=int(ui),
                 persistence=int(persistence), intensity=str(intensity), mask=str(mask), mask_scale=float(mask_scale))


def eye_metrics(card) -> Dict[str, float]:
    """What an *Eye Diagram* card (its ``PanelInfo`` or id) measures now - ``eye_height_v``, ``eye_width_ui``, ``jitter_rms_s``, ``bit_rate`` ...
    (``Eye.metrics`` lists them), and with a ``mask`` on the card ``mask_pass`` (1 or 0), ``mask_hit_ratio`` and ``mask_margin_pct``; empty
    before it has folded a frame."""
    host, win = _window()
    pid = getattr(card, "id", card)

    def read():
        for t in win.tabs.tabs():
            for p in t.panels():
                if p.panel_id == pid:
                    if p.panel_type != "eye":
                        raise ScriptError(f"the card {pid!r} is not an eye diagram")
                    return p.metrics()
        raise ScriptError(f"there is no card {pid!r}")
    return host.call_gui(read)


def _card_call(card, method: str, *args):
    """Call ``method`` of a card (its ``PanelInfo``, id, the name a script gave it or its title in the current tab) on the GUI thread."""
    host, win = _window()

    def run():
        pid = _card_key(_find_tab(win, None), card, strict=False) or getattr(card, "id", card)
        for t in win.tabs.tabs():
            for p in t.panels():
                if p.panel_id == pid:
                    if not hasattr(p, method):
                        raise ScriptError(f"the card {p.title!r} ({p.panel_type}) cannot do that: it has no {method.replace('_', ' ')}")
                    return getattr(p, method)(*args)
        raise ScriptError(f"there is no card {getattr(card, 'id', card)!r}")
    return host.call_gui(run)


def select(card, t0: float, t1: float) -> None:
    """Select the window ``t0`` .. ``t1`` on a chart card, as a Shift+drag does, so that its statistics show under the chart (and, on the
    current chart, in the Analysis and Statistics cards). The times are the chart's own: session seconds on the current, instrument, logic
    and histogram charts, seconds relative to now (negative: ``-6, -2``) on the line, step, scatter, area and strip plot widgets, the X of
    the data on a *Script Plot*."""
    _card_call(card, "select_window", float(t0), float(t1))


def clear_selection(card) -> None:
    """Forget the window selected on a chart card."""
    _card_call(card, "clear_selection")


def selection(card) -> Dict[str, Any]:
    """The window selected on a chart card and its statistics: ``{"window": [t0, t1] or None, "statistics": {trace: "min ... mean ... max ..."}}``
    (the text of the line under the chart; ``Channel.stats_between`` gives the numbers of a channel)."""
    return _card_call(card, "selection_summary")


def card_menu(card) -> List[str]:
    """The entries of a card's ⋮ menu that belong to the card - its device, channels and options (every setting of its toolbar) - as the
    user sees them; ``add_panel(..., **options)`` sets what they set."""
    host, win = _window()

    def run() -> List[str]:
        from PyQt6 import QtWidgets
        pid = _card_key(_find_tab(win, None), card, strict=False) or getattr(card, "id", card)
        for t in win.tabs.tabs():
            for p in t.panels():
                if p.panel_id == pid:
                    m = QtWidgets.QMenu()
                    p.fill_all_menu(m)
                    return [a.text() for a in m.actions() if a.text()]
        raise ScriptError(f"there is no card {getattr(card, 'id', card)!r}")
    return host.call_gui(run)


def move_panel(panel, tab) -> PanelInfo:
    """Move a card (its ``PanelInfo``, id, or the name a script gave it or its title - the current tab's card of that name first, then the other tabs') to another tab (its name or position;
    a standalone tab too) - the card itself, with its settings and any unsaved work, put next to the tab's last card. Returns its new
    ``PanelInfo``."""
    host, win = _window()

    def run() -> PanelInfo:
        dest = _find_tab(win, tab)
        pid = getattr(panel, "id", None)
        if pid is None:                                       # (a name: the current tab's card of that name first, then the other tabs')
            current = win.tabs.current_tab()
            for t in ([current] if current is not None else []) + [t for t in win.tabs.tabs() if t is not current]:
                pid = _card_key(t, panel, strict=False)
                if pid:
                    break
            pid = pid or panel
        card = next((p for t in win.tabs.tabs() for p in t.panels() if p.panel_id == pid), None)
        if card is None:
            raise ScriptError(f"there is no card {getattr(panel, 'id', panel)!r}")
        if win.tabs.tab_of(card) is not dest and not win.tabs.move_panel(card, dest):
            raise ScriptError(f"the card {card.title!r} could not be moved to the tab {dest.name!r}")
        return _info(dest, card)
    return host.call_gui(run)


def remove_panel(panel) -> None:
    """Close a card (its ``PanelInfo`` or id) in the current tab."""
    host, win = _window()
    pid = getattr(panel, "id", panel)

    def remove():
        for t in win.tabs.tabs():
            for p in t.panels():
                if p.panel_id == pid:
                    t.remove_panel(p)
                    return
        raise ScriptError(f"there is no card {pid!r}")
    host.call_gui(remove)


def screenshot(path, panel=None, tab=None) -> Path:
    """Save a picture (PNG) of a card (its ``PanelInfo`` or id), of a tab (name or position) or - by default - of the whole window.
    Returns the full path written; the folders above it are made and a relative ``path`` is taken from the script's folder (see
    ``ampersift.resolve_path``)."""
    host, win = _window()

    def grab(out: Path):
        if panel is not None:
            pid = getattr(panel, "id", panel)
            widget = next((p for t in win.tabs.tabs() for p in t.panels() if p.panel_id == pid), None)
            if widget is None:
                raise ScriptError(f"there is no card {pid!r}")
        elif tab is not None:
            widget = _find_tab(win, tab)
        else:
            widget = win
        if not widget.grab().save(str(out)):
            raise OSError("the picture could not be saved (name it .png, .jpg or .bmp)")
    with writing(path) as out:
        host.call_gui(grab, out)
    return out


def getting_started(show: bool = True) -> List[Dict[str, Any]]:
    """The first-run checklist (Help > Getting started): every step as ``{"key", "title", "hint", "done", "optional", "action"}`` - ``device`` (a source exists), ``connect``,
    ``data`` (a source delivered), ``marker``, ``record``, ``script`` (the Scripts tab was opened), ``automate`` (remote control or a publisher runs; optional). The application
    ticks them itself, and a step that was done stays done. With ``show`` (default) the checklist window opens when there is a window; without one only the list is returned."""
    host = current_host()
    ctx = host.ctx

    def go():
        from ..ui import getting_started as gs
        win = host.window
        rows = gs.status(ctx, win)
        if show and win is not None:
            win.show_getting_started()
        return rows
    return host.call_gui(go)


def status(text: str) -> None:
    """Show ``text`` as the application's status message."""
    host = current_host()
    host.call_gui(host.ctx.status_message.emit, str(text))


# ------------------------------------------------------------------------------------------------------- a plot of your data
SCOPE_COLORS = {"CH1": "#ffd23f", "CH2": "#22d3ee", "CH3": "#ff6b9d", "CH4": "#7ddf64"}      # (the colours of the Oscilloscope card)


def _numbers(name: str, values) -> np.ndarray:
    try:
        arr = np.array(values, dtype=float)                       # (a copy: the GUI thread draws from it while the script goes on)
    except (TypeError, ValueError):
        raise ScriptError(f"{name} must be numbers (a list or a numpy array)") from None
    if arr.ndim != 1:
        raise ScriptError(f"{name} must be one-dimensional, not {arr.ndim}-dimensional")
    return arr


class Plot:
    """A *Script Plot* card: a plot of data the script draws - ``line(name, x, y)`` one trace (drawing a name again replaces it),
    ``frame(frame)`` every channel of an oscilloscope frame against time. The mouse zooms and pans it; double-click shows all."""

    def __init__(self, host, panel_id: str) -> None:
        self._host, self.id = host, panel_id

    def __repr__(self) -> str:
        return f"<Plot {self.id}>"

    def _call(self, method: str, *args, **kwargs):
        host, win = _window()

        def run():
            card = next((p for t in win.tabs.tabs() for p in t.panels() if p.panel_id == self.id), None)
            if card is None:
                raise ScriptError("the plot card was closed")
            return getattr(card, method)(*args, **kwargs)
        return host.call_gui(run)

    def line(self, name: str, x, y=None, color: str = "", width: float = 1.5, symbols: bool = False) -> None:
        """Draw the trace ``name``: ``y`` against ``x`` (with one argument, against 0, 1, 2 ...). ``color`` is ``"#rrggbb"`` (default: the
        next colour of the widget library), ``width`` 0 draws no line, ``symbols`` marks the points - ``line("peaks", t, v, width=0,
        symbols=True)`` marks events. NaN breaks the line."""
        if y is None:
            y, x = x, None
        yv = _numbers("y", y)
        xv = np.arange(len(yv), dtype=float) if x is None else _numbers("x", x)
        if len(xv) != len(yv):
            raise ScriptError(f"x has {len(xv)} values and y has {len(yv)}: they must be as long as each other")
        self._call("set_trace", str(name), xv, yv, color, float(width), bool(symbols))

    def frame(self, frame, channels: Optional[Sequence[str]] = None, unit: str = "ms") -> None:
        """Draw an oscilloscope frame (``scope.wait_frame()``): a trace per channel (or the ``channels`` given) in volts against time from the
        trigger point in ``unit`` (``"s"``, ``"ms"``, ``"us"``); the axis titles are set when the plot has none. Drawing the next frame
        replaces these traces - a live display."""
        if not (hasattr(frame, "channels") and hasattr(frame, "times_s")):
            raise ScriptError("frame() takes a frame from scope.wait_frame()")
        scale = {"s": 1.0, "ms": 1e3, "us": 1e6}.get(unit)
        if scale is None:
            raise ScriptError("unit is 's', 'ms' or 'us'")
        names = list(channels) if channels is not None else list(frame.channels)
        missing = [c for c in names if c not in frame.channels]
        if missing:
            raise ScriptError(f"the frame has no channel {missing[0]!r} (it has {', '.join(frame.channels)})")
        t = frame.times_s() * scale
        for name in names:
            self.line(name, t, frame.channels[name], color=SCOPE_COLORS.get(name, ""))
        self.labels(x=f"time from the trigger ({unit})", y="volts", only_empty=True)

    def remove(self, name: str) -> bool:
        """Remove a trace; False when there is none of that name."""
        return bool(self._call("remove_trace", str(name)))

    def clear(self) -> None:
        """Remove every trace."""
        self._call("clear")

    def traces(self) -> List[str]:
        """The names of the traces drawn."""
        return list(self._call("trace_names"))

    def labels(self, title: Optional[str] = None, x: Optional[str] = None, y: Optional[str] = None, only_empty: bool = False) -> None:
        """The card's title and the titles of the X and Y axes (``None`` leaves one as it is); ``only_empty`` sets only those not set yet."""
        self._call("labels", title, x, y, only_empty)

    def log_axes(self, x: Optional[bool] = None, y: Optional[bool] = None) -> None:
        """Logarithmic X and / or Y axis (data must be positive on a log axis); ``None`` leaves one as it is."""
        self._call("set_log", x, y)

    def fit(self) -> None:
        """Show all the data (as a double-click does; the view then follows new data again)."""
        self._call("fit")

    def select(self, x0: float, x1: float) -> None:
        """Select the window ``x0`` .. ``x1`` (X of the data, as a Shift+drag does): the statistics of every trace there show under the plot."""
        self._call("select_window", float(x0), float(x1))

    def selection(self) -> Dict[str, Any]:
        """``{"window": [x0, x1] or None, "statistics": {trace: "min ... mean ... max ..."}}`` of the selected window."""
        return self._call("selection_summary")

    def clear_selection(self) -> None:
        """Forget the selected window."""
        self._call("clear_selection")

    def screenshot(self, path) -> Path:
        """A PNG of the card; returns the full path written (path rules as for exports)."""
        return screenshot(path, panel=self.id)

    def close(self) -> None:
        """Close the card."""
        remove_panel(self.id)


def plot(title: str = "", tab=None, x_label: str = "", y_label: str = "", log_x: bool = False, log_y: bool = False,
         reuse: bool = True) -> Plot:
    """A *Script Plot* card in a tab (default the current one), as a ``Plot``: draw into it with ``line`` / ``frame``. ``title`` is the
    card's title (and its name for finding it again), ``x_label`` / ``y_label`` the axis titles. The tab's card of that name is **reused**
    when there is one - emptied, so the script draws it afresh; the axis titles and log axes given are applied, the others stay as the user set them. ``reuse=False`` always
    adds a card."""
    config = {k: v for k, v in (("x_label", x_label), ("y_label", y_label), ("log_x", bool(log_x)), ("log_y", bool(log_y)),
                                ("title", str(title))) if v}
    info, created = _add_or_reuse("script_plot", tab, config, reuse)
    handle = Plot(current_host(), info.id)
    if not created:
        handle.clear()
    return handle


# ---------------------------------------------------------------------------------------------------- saved layouts
def layouts() -> List[str]:
    """The workspaces saved under a name (View > Workspaces), sorted."""
    return current_host().ctx.settings.workspace_names()


def save_layout(name: str) -> None:
    """Save the tabs and cards as workspace ``name``."""
    host, win = _window()

    def save() -> None:
        host.ctx.settings.save_workspace(str(name), win.tabs.state())
        host.ctx.save_settings()
    host.call_gui(save)


def load_layout(name: str) -> None:
    """Replace the tabs by those of the saved workspace ``name``."""
    host, win = _window()
    state = host.ctx.settings.data["workspaces"].get(name)
    if not state:
        raise ScriptError(f"there is no saved workspace {name!r}; the workspaces are {', '.join(map(repr, layouts())) or 'none'}")
    host.call_gui(win.tabs.restore, state)


def delete_layout(name: str) -> None:
    host = current_host()

    def drop() -> None:
        host.ctx.settings.delete_workspace(name)
        host.ctx.save_settings()
    host.call_gui(drop)


def reset_layout() -> None:
    """Back to the default tabs (Main Analysis, Battery Test, Wakeup Analysis)."""
    host, win = _window()
    host.call_gui(win.tabs.build_default)


# ------------------------------------------------------------------------------------------------------ the displays
def pause_display(paused: bool = True) -> None:
    """Freeze (or unfreeze) the live displays: acquisition and recording continue."""
    host = current_host()
    host.call_gui(host.ctx.set_display_paused, bool(paused))


def live_window(seconds: float) -> None:
    """How much recent data the live displays show (seconds)."""
    host = current_host()
    host.call_gui(host.ctx.set_live_window, float(seconds))


def downsample(factor: float) -> None:
    """The display down-sampling factor (1 = automatic: at most one column per pixel)."""
    host = current_host()
    host.call_gui(host.ctx.set_display_factor, float(factor))


def focus(source) -> None:
    """Make a device the focus of the cards that follow the sidebar's selection (a device, its name or id; None clears it)."""
    host = current_host()
    sid = ""
    if source is not None:
        from . import devices
        sid = devices.device(source).id
    host.call_gui(host.ctx.set_focus_source, sid)
