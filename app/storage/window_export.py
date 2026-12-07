"""Export a time window of a session as a new, self-contained recording.

Uses the recorder's own writers, so the result is in exactly the same format as a live
recording and opens like any other session.  Original session times are kept; lost-sample
NaN gaps and run boundaries are preserved.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np

from .. import __version__
from .recording import (FORMAT_NAME, FORMAT_VERSION, EventJournal, PowerWriter, UartWriter, _atomic_json,
                        _safe_name)


def export_window_recording(session, t0_ns: float, t1_ns: float, out_root, name: str = "",
                            source_ids=None, progress: Optional[Callable[[float], None]] = None,
                            cancel: Optional[Callable[[], bool]] = None) -> Path:
    root = Path(out_root)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = f"{stamp}_{_safe_name(name or session.name)}_window"
    path = root / base
    n = 1
    while path.exists():
        n += 1
        path = root / f"{base}{n}"
    (path / "power").mkdir(parents=True)
    (path / "uart").mkdir()
    ids = set(source_ids) if source_ids is not None else set(session.sources)
    errors: List[str] = []
    sources: List[dict] = []
    summaries: Dict[str, dict] = {}
    streams = [s for sid, s in session.streams.items() if sid in ids]
    span = max(1.0, t1_ns - t0_ns)
    for k, st in enumerate(streams):
        w = PowerWriter(path / "power", st, errors.append)
        last_run = None
        for t, x, lg, run in st.iter_raw(t0_ns, t1_ns, chunk=1 << 18):
            if cancel is not None and cancel():
                break
            if run != last_run:
                w.on_run_begin(st, int(t[0]), "export")
                last_run = run
            w.on_samples(st, 0, x.astype(np.float32), lg, int(t[0]))
            if progress:
                progress((k + min(1.0, (float(t[-1]) - t0_ns) / span)) / max(1, len(streams)))
        summaries[st.source_id] = w.close()
        info = session.sources.get(st.source_id)
        sources.append({"id": st.source_id, "kind": "ppk2", "name": st.name, "color": st.color,
                        "config": (info.meta.get("config", {}) if info else {}),
                        "power": {"rate_hz": st.rate_hz, "with_logic": st.with_logic, "voltage_mv": st.voltage_mv,
                                  "voltage_basis": st.voltage_basis, "meta": st.meta,
                                  "samples_flushed": summaries[st.source_id]["samples"]}})
    log = session.log
    if log is not None and log.end > log.start:
        writers: Dict[str, UartWriter] = {}
        lo = log.lower_bound(t0_ns)
        hi = log.lower_bound(t1_ns + 1)
        for seq in range(lo, hi):
            r = log.get(seq)
            if r is None or r.source_id not in ids:
                continue
            uw = writers.get(r.source_id)
            if uw is None:
                uw = writers[r.source_id] = UartWriter(path / "uart", r.source_id)
            uw.write(r.t_ns, r.text, r.flags)
        for sid, uw in writers.items():
            uw.close()
            info = session.sources.get(sid)
            sources.append({"id": sid, "kind": "uart", "name": info.name if info else sid,
                            "color": info.color if info else "#aaaaaa", "config": {}})
    journal = EventJournal(path / "events.jsonl")
    for ev in session.events.query(int(t0_ns), int(t1_ns), kinds=("marker", "annotation", "external")):
        journal.append("add", ev)
    _atomic_json(path / "manifest.json", {
        "format": FORMAT_NAME, "format_version": FORMAT_VERSION, "app_version": __version__,
        "name": f"{name or session.name} (window)", "status": "complete", "created_wall_ns": time.time_ns(),
        "clock": {"t0_wall_ns": session.clock.t0_wall_ns, "t0_perf_ns": session.clock.t0_perf_ns,
                  "unit": "ns since session start"},
        "segments": [{"start_ns": int(t0_ns), "end_ns": int(t1_ns)}], "sources": sources, "rules": [],
        "summaries": summaries, "error": "; ".join(errors),
        "exported_from": {"session": session.name, "window_ns": [int(t0_ns), int(t1_ns)]}})
    return path
