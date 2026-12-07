"""Export: write what was measured to files - CSV of a source's data, the UART log, a scope frame, an analysis, a window as a recording.

A window is the last ``seconds`` of data, or ``t0`` .. ``t1`` in seconds on the session timeline (``ampersift.now``); by default the
whole retained data. A ``path`` is a ``str`` or a ``pathlib.Path``; ``~`` is the home folder, a relative path is taken from the folder of
the saved script (else ``<config dir>/scripts``), the folders above it are made, and a file that cannot be written raises ``ScriptError``
naming it; the console notes the full path written (``paths.py``). The functions return the number of rows written (``analysis`` the
path, ``window_recording`` the folder it made).
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np

from ..core.events import KIND_ANNOTATION, KIND_MARKER
from ..devices import specs as S
from ..storage import export as _export
from ..storage.scope_store import export_frame_csv
from ..storage.window_export import export_window_recording
from . import devices
from .paths import _reason, writing
from .runtime import DeviceError, ScriptError, current_host, note


def _window(sess, streams, seconds: Optional[float], t0: Optional[float], t1: Optional[float]):
    """(t0_ns, t1_ns) of the requested window, from the extent of the data."""
    ext = None
    for st in streams:
        r = st.time_range() if hasattr(st, "time_range") else None
        if r:
            ext = r if ext is None else (min(ext[0], r[0]), max(ext[1], r[1]))
    if ext is None and sess is not None:
        ext = sess.time_extent()
    if ext is None:
        return 0, 0
    if seconds is not None:
        return ext[1] - int(float(seconds) * 1e9), ext[1]
    return (ext[0] if t0 is None else int(float(t0) * 1e9)), (ext[1] if t1 is None else int(float(t1) * 1e9))


def csv(source, path, seconds: Optional[float] = None, t0: Optional[float] = None, t1: Optional[float] = None, mode: str = "raw",
        session: str = "live") -> int:
    """CSV of one source's data: a PPK2 / Arc's samples (``mode="raw"`` every sample, ``"envelope"`` min / max / mean per display
    column), a multimeter / supply / attenuator / chamber's readings, a LuxProbe's numeric properties, a UART's lines, a scope's newest frame. Returns the rows."""
    host = current_host()
    dev = devices.device(source)
    kind = dev.spec.kind
    if kind in S.POWER_KINDS:
        sess = host.ctx.session(session)
        st = host.ctx.stream((session, dev.id))
        if st is None:
            raise DeviceError(f"{dev.name} has no samples in session {session!r}.")
        a, b = _window(sess, [st], seconds, t0, t1)
        if mode not in ("raw", "envelope"):
            raise ScriptError("mode must be 'raw' or 'envelope'")
        with writing(path) as out:
            return _export.export_power_csv(st, a, b, out, mode=mode)
    if kind in S.INSTRUMENT_KINDS + S.VISION_KINDS:
        se = host.ctx.series((session, dev.id))
        if se is None:
            raise DeviceError(f"{dev.name} has no readings in session {session!r}.")
        a, b = _window(host.ctx.session(session), [se], seconds, t0, t1)
        with writing(path) as out:
            return _export.export_series_csv(se, out, a, b, wall0_s=host.ctx.session(session).clock.t0_wall_ns / 1e9)
    if kind == S.KIND_UART:
        return log(path, dev, seconds, t0, t1, session)
    return frame(dev, path)


def log(path, source=None, seconds: Optional[float] = None, t0: Optional[float] = None, t1: Optional[float] = None,
        session: str = "live") -> int:
    """CSV of UART lines (``seq, time_s, source_id, source_name, flags, text``): all UARTs, or one ``source``. Returns the rows."""
    host = current_host()
    sess = host.ctx.session(session)
    if sess is None:
        raise ScriptError(f"there is no session {session!r}")
    if sess.log is None:
        raise ScriptError(f"session {session!r} has no UART log")
    a, b = _window(sess, [], seconds, t0, t1)
    names = {sid: sess.source_name(sid) for sid in sess.uart_ids()}
    store = sess.log
    seqs = None
    if source is not None:
        sid = devices.device(source).id
        mine = store.source_name_index(sid)
        start = store.start
        seqs = (np.nonzero(store.source_indices(start, store.end) == mine)[0] + start).tolist() if mine >= 0 else []
    with writing(path) as out:
        return _export.export_log_csv(store, out, seqs=seqs, t0_ns=a, t1_ns=b, names=names)


def frame(source, path) -> int:
    """CSV of an oscilloscope frame: a ``ScopeFrame``, or the newest frame of a scope (``ampersift.scope()``). Returns the rows."""
    host = current_host()
    if hasattr(source, "channels") and hasattr(source, "sample_rate"):
        f = source
    else:
        dev = devices.device(source)
        if not isinstance(dev, devices.Scope):
            raise DeviceError(f"{dev.name} is not an oscilloscope.")
        f = dev.frame()
        if f is None:
            raise DeviceError(f"{dev.name} has not delivered a frame yet.", "Run it and wait_frame() first.")
    with writing(path) as out:
        return export_frame_csv(f, out, wall0_s=host.ctx.live.clock.t0_wall_ns / 1e9)


def analysis(path, **sections) -> Path:
    """One JSON document from named sections - ``analysis("r.json", mean=1.2e-3, runs=[...])`` (dicts, lists, numbers, numpy values).
    Returns the path written."""
    current_host()
    with writing(path) as out:
        _export.export_analysis_json(out, **sections)
    return out


def window_recording(t0: float, t1: float, name: str = "", session: str = "live") -> Path:
    """Save the window ``t0`` .. ``t1`` (s) of a session as a new recording in the recordings folder; returns its folder."""
    host = current_host()
    sess = host.ctx.session(session)
    if sess is None:
        raise ScriptError(f"there is no session {session!r}")
    root = Path(host.ctx.settings.recordings_dir())
    try:
        root.mkdir(parents=True, exist_ok=True)
        folder = export_window_recording(sess, int(float(t0) * 1e9), int(float(t1) * 1e9), root, name=name)
    except OSError as exc:
        raise ScriptError(f"cannot write a recording in {root}: {_reason(exc)}") from None
    note(f"wrote {folder}")
    return folder


def events_csv(path, session: str = "live") -> int:
    """CSV of the markers and annotations of a session (``time_s, kind, label, source``). Returns the rows."""
    host = current_host()
    sess = host.ctx.session(session)
    if sess is None:
        raise ScriptError(f"there is no session {session!r}")
    rows = [[f"{e.t_ns / 1e9:.9f}", e.kind, e.label, e.source_id] for e in sess.events.all((KIND_MARKER, KIND_ANNOTATION))]
    with writing(path) as out:
        return _export.export_table_csv(["time_s", "kind", "label", "source"], rows, out)
