"""CSV / JSON export of power windows, logs and analysis results.

Exports run on the calling thread with ``progress`` and ``cancel`` callbacks so
the UI can run them in a worker without freezing.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence

import numpy as np

from ..core.units import Quantity
from .log_store import LogStoreBase, LogView
from .power_stream import PowerStream, WindowStats


def export_power_csv(stream: PowerStream, t0_ns: float, t1_ns: float, path, *, mode: str = "raw",
                     max_points: int = 100_000, include_logic: bool = True,
                     progress: Optional[Callable[[float], None]] = None,
                     cancel: Optional[Callable[[], bool]] = None) -> int:
    """Write [t0, t1] as CSV. ``mode='raw'``: every sample; ``'envelope'``: min/max/mean columns.

    Time is seconds on the session timeline.  Raw export is exact; the envelope is
    the decimated view and is labelled as such in the header.  Returns rows written.
    """
    rows = 0
    logic = include_logic and stream.with_logic and mode == "raw"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        fh.write(f"# source={stream.name} id={stream.source_id} rate_hz={stream.rate_hz:g} "
                 f"window_s=[{t0_ns / 1e9:.9f},{t1_ns / 1e9:.9f}] mode={mode}\n")
        if mode == "raw":
            fh.write("# NaN current = lost sample (time grid preserved); run = continuous acquisition run\n")
            fh.write("time_s,current_uA" + (",logic_byte" if logic else "") + ",run\n")
            span = max(1.0, t1_ns - t0_ns)
            for t, x, lg, run in stream.iter_raw(t0_ns, t1_ns, chunk=1 << 18):
                if cancel is not None and cancel():
                    break
                cols = [np.char.mod("%.9f", t / 1e9), np.char.mod("%.6f", x)]
                if logic:
                    cols.append(lg.astype(np.int64).astype(str))
                cols.append(np.full(len(x), run).astype(str))
                for line in zip(*cols):
                    fh.write(",".join(line) + "\n")
                rows += len(x)
                if progress:
                    progress(min(1.0, (float(t[-1]) - t0_ns) / span))
        elif mode == "envelope":
            fh.write("# decimated min/max/mean per column (display resolution); use mode=raw for exact samples\n")
            fh.write("time_s,min_uA,max_uA,mean_uA,run\n")
            for env in stream.query_envelope(t0_ns, t1_ns, max_points):
                for t, a, b, c in zip(env.t_ns, env.mn, env.mx, env.mean):
                    fh.write(f"{t / 1e9:.9f},{a:.6f},{b:.6f},{c:.6f},{env.run_index}\n")
                    rows += 1
        else:
            raise ValueError("mode must be 'raw' or 'envelope'")
    if progress:
        progress(1.0)
    return rows


def export_log_csv(store: LogStoreBase, path, *, view: Optional[LogView] = None, seqs: Optional[Sequence[int]] = None,
                   t0_ns: Optional[float] = None, t1_ns: Optional[float] = None, names: Optional[dict] = None,
                   cancel: Optional[Callable[[], bool]] = None) -> int:
    """UART rows -> CSV (seq, time_s, source_id, source_name, flags, text).

    Rows come from ``seqs``, else a filtered ``view``, else the whole store, then are
    limited to [t0, t1] if given.
    """
    names = names or {}
    if seqs is None:
        if view is not None:
            seqs = [view.seq_at(i) for i in range(len(view))]
        else:
            seqs = range(store.start, store.end)
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["seq", "time_s", "source_id", "source_name", "flags", "text"])
        for done, seq in enumerate(seqs):
            if cancel is not None and done % 2000 == 0 and cancel():
                break
            r = store.get(int(seq))
            if r is None:
                continue
            if t0_ns is not None and r.t_ns < t0_ns or t1_ns is not None and r.t_ns > t1_ns:
                continue
            w.writerow([r.seq, f"{r.t_ns / 1e9:.9f}", r.source_id, names.get(r.source_id, r.source_id), r.flags, r.text])
            n += 1
    return n


def quantities_rows(items: Iterable) -> List[List[str]]:
    rows = []
    for name, q in items:
        rows.append([name, f"{q.value:.9g}", q.unit, q.basis.value, q.note])
    return rows


def export_quantities_csv(items: Iterable, path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["quantity", "value", "unit", "basis", "note"])
        w.writerows(quantities_rows(items))


def export_table_csv(header: Sequence[str], rows: Iterable[Sequence], path) -> int:
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for r in rows:
            w.writerow(r)
            n += 1
    return n


def export_analysis_json(path, **sections) -> None:
    """Write named sections (dicts/lists, Quantity lists, WindowStats) as one JSON document."""
    def conv(o):
        if isinstance(o, Quantity):
            return {"value": o.value, "unit": o.unit, "basis": o.basis.value, "note": o.note}
        if isinstance(o, WindowStats):
            return {"window_ns": [o.t0_ns, o.t1_ns],
                    **{n: conv(q) for n, q in o.quantities()}}
        if hasattr(o, "__dataclass_fields__"):
            return {k: conv(getattr(o, k)) for k in o.__dataclass_fields__ if k not in ("stream",)}
        if isinstance(o, dict):
            return {k: conv(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [conv(x) for x in o]
        if isinstance(o, np.generic):
            return o.item()
        if isinstance(o, np.ndarray):
            return o.tolist()
        if hasattr(o, "value") and hasattr(o, "name") and not isinstance(o, (str, int, float)):
            return o.value
        return o
    Path(path).write_text(json.dumps({k: conv(v) for k, v in sections.items()}, indent=2), encoding="utf-8")


def export_series_csv(series, path, t0_ns: Optional[int] = None, t1_ns: Optional[int] = None, wall0_s: float = 0.0) -> int:
    """Readings of a multimeter / power supply as CSV: time (s since the session start), wall-clock time, then one column per
    channel in its unit (the unit in force at that reading). Returns the number of rows written."""
    t, v = series.rows(t0_ns, t1_ns)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["time_s", "wall_s"] + [f"{c.name} [{c.unit}]" for c in series.channels])
        for ti, row in zip(t, v):
            w.writerow([f"{int(ti) / 1e9:.6f}", f"{wall0_s + int(ti) / 1e9:.6f}"] + [f"{x:.9g}" for x in row])
    return len(t)
