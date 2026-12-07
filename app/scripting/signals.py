"""Signals: your own numbers as channels.

The widget cards (gauges, readouts, plots, statistics, data logs ...) show *channels* - what a device measures. A number a script computes
or tracks - the peak-to-peak of a captured frame, the charge drawn so far, a battery level - becomes one with ``signal(name, unit)``:
``Signal.set(value)`` publishes a reading, and the channel appears in the channel menu of every widget card under *Script* (and in
``ampersift.channels(kind="signal")``). A unit of ``"%"`` gives the gauges a fixed 0 .. 100 scale. Signals live while the application runs;
they are shown live, not recorded - export what you need.
"""
from __future__ import annotations

from typing import List, Optional, Sequence

import numpy as np

from ..ui.channels import KIND_VIRTUAL, SIGNAL_SOURCE, SIGNAL_SOURCE_NAME, channel_key
from . import channels as _channels
from .runtime import Host, ScriptError, current_host


class Signal:
    """A channel a script publishes. ``set(value)`` adds a reading (now, or at a session time ``t``), ``extend`` several, ``clear`` forgets the
    readings, ``remove`` deletes the channel; ``channel`` is its ``Channel`` handle (``latest()``, ``window()``, ``stats()``) and ``key`` the
    string a widget card's ``keys=[...]`` takes."""

    def __init__(self, host: Host, name: str) -> None:
        self._host, self.name = host, name

    def __repr__(self) -> str:
        return f"<Signal {self.name!r} [{self.unit}]>"

    @property
    def _store(self):
        return self._host.ctx.script_signals

    def _need(self) -> None:
        if not self._store.has(self.name):
            raise ScriptError(f"the signal {self.name!r} was removed")

    @property
    def unit(self) -> str:
        return self._store.style(self.name)[0]

    @property
    def color(self) -> str:
        return self._store.style(self.name)[1]

    @property
    def label(self) -> str:
        """How the widget cards name it: ``"Script · <name>"``."""
        return f"{SIGNAL_SOURCE_NAME} · {self.name}"

    @property
    def channel(self) -> _channels.Channel:
        """The ``Channel`` handle of the signal."""
        return _channels.channel(self.key)

    @property
    def key(self) -> str:
        """The channel key a widget card takes: ``add_panel("w_gauge", keys=[signal.key])``."""
        self._need()
        return channel_key(KIND_VIRTUAL, "live", SIGNAL_SOURCE, self.name)

    def set(self, value: float, t: Optional[float] = None) -> None:
        """Publish a reading: ``value`` now, or at ``t`` seconds on the session timeline (readings stay in time order). NaN is an overload."""
        self._need()
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise ScriptError(f"a signal takes a number, not {value!r}") from None
        t_ns = self._host.ctx.live.clock.now() if t is None else int(float(t) * 1e9)
        self._store.append(self.name, t_ns, v)

    def extend(self, values: Sequence[float], t: Sequence[float]) -> None:
        """Publish several readings at once: ``values`` at the session times ``t`` (seconds, in order)."""
        self._need()
        v, tt = np.array(values, dtype=float), np.array(t, dtype=float)
        if v.ndim != 1 or v.shape != tt.shape:
            raise ScriptError("values and t must be one-dimensional and as long as each other")
        self._store.extend(self.name, np.round(tt * 1e9).astype(np.int64), v)

    def latest(self) -> Optional[float]:
        """The newest reading, None before the first."""
        self._need()
        got = self._store.last(self.name)
        return None if got is None else float(got[1])

    def clear(self) -> None:
        """Forget the readings (the channel stays)."""
        self._need()
        self._store.clear(self.name)

    def remove(self) -> None:
        """Delete the channel: cards that show it no longer find it."""
        self._store.remove(self.name)


def signal(name: str, unit: str = "", color: str = "") -> Signal:
    """Make (or find) the published channel ``name`` and return its ``Signal``. ``unit`` is shown by the widget cards (``"V"``, ``"Hz"``;
    ``"%"`` gives the gauges a fixed 0 .. 100 scale); ``color`` is ``"#rrggbb"`` (default: the next colour of the widget library).
    Calling it again for the same name returns the same channel (a unit or colour given replaces the old one)."""
    host = current_host()
    if not isinstance(name, str) or not name.strip() or "\n" in name:
        raise ScriptError("a signal needs a name: a short text on one line")
    host.ctx.script_signals.define(name, str(unit), str(color))
    return Signal(host, name)


def signals() -> List[Signal]:
    """The channels scripts published, in the order they were made."""
    host = current_host()
    return [Signal(host, n) for n in host.ctx.script_signals.names()]
