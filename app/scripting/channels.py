"""Channels: the numbers the application receives, as handles a script reads.

A channel is one stream of readings with a name and a unit - the current of a PPK2 / Otii Arc (``I``, amperes), a channel of a bench
instrument (a multimeter's reading, a supply's ``V`` / ``I`` / ``P``, an attenuator channel, a chamber's ``T``), a *field* found in
the lines of a UART (``temp=23.5``) or a number a script publishes (``signals.py``). It is the same list the widget cards pick from
(``ui/channels.py``). Values are in the unit of the channel; times are seconds relative to now.
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional, Tuple

import numpy as np

from ..ui import channels as _layer
from ..ui.channels import KIND_FIELD, KIND_POWER, KIND_SERIES, KIND_VIRTUAL, ChannelData, ChannelInfo
from .runtime import Host, ScriptError, current_host

KIND_NAMES = {KIND_POWER: "power", KIND_SERIES: "instrument", KIND_FIELD: "field", KIND_VIRTUAL: "signal"}


class Channel:
    """One channel of one source. ``latest()`` is its newest value, ``window(seconds)`` the recent past, ``stats(seconds)`` its statistics (``stats_between(t0, t1)`` those of a stretch of it)."""

    def __init__(self, host: Host, data: ChannelData) -> None:
        self._host, self._data = host, data

    def __repr__(self) -> str:
        return f"<Channel {self.label!r} [{self.unit}]>"

    # ---- identity
    @property
    def key(self) -> str:
        return self._data.key

    @property
    def label(self) -> str:
        """``"PPK A · I"``: the source's name and the channel's."""
        return self._data.label

    @property
    def name(self) -> str:
        return self._data.name

    @property
    def unit(self) -> str:
        return self._data.unit

    @property
    def source(self) -> str:
        """The id of the source the channel belongs to."""
        return self._data.info.source

    @property
    def source_name(self) -> str:
        return self._data.info.source_name

    @property
    def session(self) -> str:
        """``"live"`` or the id of an opened recording."""
        return self._data.info.session

    @property
    def kind(self) -> str:
        """``"power"`` (PPK2 / Arc current), ``"instrument"``, ``"field"`` (a number found in UART lines) or ``"signal"`` (a number a
        script published with ``ampersift.signal``)."""
        return KIND_NAMES[self._data.info.kind]

    # ---- reading
    def _read(self, fn, *args):
        """Reads of a UART field first let the field tracker scan the new lines (it belongs to the GUI thread)."""
        if self._data.info.kind != KIND_FIELD:
            return fn(*args)
        ctx = self._host.ctx
        return self._host.call_gui(lambda: (ctx.uart_fields.update(force=True), fn(*args))[1])

    def alive(self) -> bool:
        """Whether the channel still exists (its device was not removed, its field still appears)."""
        return bool(self._read(self._data.alive))

    def latest(self) -> Optional[float]:
        """The newest value (NaN: an overload), None before the first reading."""
        got = self._read(self._data.latest)
        return None if got is None else float(got[1])

    def age(self) -> Optional[float]:
        """Seconds since the newest reading, None before the first one."""
        got = self._read(self._data.latest)
        return None if got is None else float(got[0])

    def window(self, seconds: float, max_points: int = 1200) -> Tuple[np.ndarray, np.ndarray]:
        """``(t, value)`` of the last ``seconds``, decimated to at most ``max_points`` (a PPK2's mean per column); ``t`` in [-seconds, 0]."""
        return self._read(self._data.window, float(seconds), int(max_points))

    def values(self, seconds: float, max_points: int = 20000) -> Tuple[np.ndarray, np.ndarray]:
        """``(t, value)`` of the readings of the last ``seconds`` as they are (a PPK2: a ``max_points`` envelope)."""
        return self._read(self._data.values, float(seconds), int(max_points))

    def stats(self, seconds: float) -> Optional[Dict[str, float]]:
        """``n, last, min, max, mean, std, rms, median, pkpk, rate`` of the last ``seconds``; None without readings."""
        return self._read(self._data.stats, float(seconds))

    def stats_between(self, t0: float, t1: float) -> Optional[Dict[str, float]]:
        """The same statistics of the readings between ``t0`` and ``t1`` seconds relative to now (both negative: ``stats_between(-6, -2)`` is
        the four seconds that ended two seconds ago); None without readings."""
        return self._read(self._data.stats_between, float(t0), float(t1))

    def _connect_source(self) -> None:
        """A wait for readings of a live source connects the source first (the device calls' rule: see ``ampersift.auto_connect``)."""
        if self._data.info.session == "live":
            from . import devices
            spec = self._host.ctx.manager.specs.get(self._data.info.source)
            if spec is not None:
                devices._wrap(self._host, spec)._need_connection()

    def wait(self, condition=None, timeout: Optional[float] = 10.0):
        """Wait for a reading: the next one that arrives, or - with ``condition`` - the first value (the current one included) for which
        ``condition(value)`` is true. Connects the source first when it is not connected. Returns the value; raises ``TimeoutError`` after
        ``timeout`` seconds (None: wait for ever)."""
        from .runtime import wait_until
        self._connect_source()
        t0 = time.monotonic()

        def fresh():
            got = self._read(self._data.latest)
            if got is None:
                return None
            age, v = float(got[0]), float(got[1])
            if condition is None:
                return (v,) if time.monotonic() - t0 - age >= -0.001 else None      # (a reading that arrived after the call)
            return (v,) if condition(v) else None
        got = wait_until(fresh, timeout, raise_on_timeout=True, what=f"a reading of {self.label}")
        return got[0]


def _handle(host: Host, info: ChannelInfo) -> Channel:
    return Channel(host, ChannelData(host.ctx, info))


def channels(kind: Optional[str] = None, source=None, session: Optional[str] = None) -> List[Channel]:
    """Every channel there is now, the live session first. Narrow it with ``kind`` (``"power"``, ``"instrument"``, ``"field"``, ``"signal"``), a
    ``source`` (a device, its name or its id) or a ``session`` (``"live"`` or a recording's id)."""
    host = current_host()
    infos = host.call_gui(_layer.list_channels, host.ctx)
    sid = None if source is None else getattr(source, "id", None) or _source_id(host, source)
    out = []
    for i in infos:
        if kind is not None and KIND_NAMES[i.kind] != kind:
            continue
        if sid is not None and i.source != sid:
            continue
        if session is not None and i.session != session:
            continue
        out.append(_handle(host, i))
    return out


def _source_id(host: Host, source) -> str:
    mgr = host.ctx.manager
    if source in mgr.specs:
        return str(source)
    for spec in mgr.specs.values():
        if spec.name == source:
            return spec.id
    return str(source)


def channel(source, name: Optional[str] = None) -> Channel:
    """One channel: ``channel("PPK A · I")`` / ``channel(key)``, or a source and a channel name - ``channel("Bench PSU", "V")``,
    ``channel(psu, "I")``. Raises ``ScriptError`` listing the channels there are."""
    host = current_host()
    infos = host.call_gui(_layer.list_channels, host.ctx)
    if name is None:
        for i in infos:
            if source in (i.key, i.label):
                return _handle(host, i)
    else:
        sid = getattr(source, "id", None) or _source_id(host, source)
        for i in infos:
            if i.source == sid and i.name == name and i.session == "live":
                return _handle(host, i)
    names = ", ".join(i.label for i in infos if i.session == "live") or "none"
    raise ScriptError(f"no channel {source!r}{'' if name is None else ' ' + repr(name)}; there are: {names}")


def read(source, name: Optional[str] = None) -> Optional[float]:
    """The newest value of a channel (see ``channel``), None before its first reading."""
    return channel(source, name).latest()
