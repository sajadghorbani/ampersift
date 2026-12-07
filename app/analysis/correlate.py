"""Correlate reference events (logic edges, UART pattern hits, markers) with current
spikes and nearby UART messages."""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from ..storage.log_store import LogStoreBase
from ..storage.power_stream import PowerStream
from .peaks import Peak


@dataclass
class Ref:
    t_ns: int
    label: str
    kind: str = ""
    source_id: str = ""


@dataclass
class CorrRow:
    ref: Ref
    peak: Optional[Peak] = None                # first current event starting in [t-pre, t+post]
    peak_dt_ns: Optional[int] = None           # peak start - reference time
    window_max_ua: Optional[float] = None
    window_mean_ua: Optional[float] = None
    window_charge_uc: Optional[float] = None
    logs: List[dict] = field(default_factory=list)   # nearest UART rows: {seq,t_ns,dt_ns,source_id,text}


def correlate(refs: Sequence[Ref], stream: Optional[PowerStream], peaks: Optional[Sequence[Peak]],
              log: Optional[LogStoreBase], *, pre_ns: int = 1_000_000, post_ns: int = 20_000_000,
              log_k: int = 2) -> List[CorrRow]:
    """For every reference event report what the current and the UART did around it.

    ``window_*`` figures are exact statistics of the samples in [t, t + post].
    """
    peaks = sorted(peaks or [], key=lambda p: p.t_start_ns)
    starts = [p.t_start_ns for p in peaks]
    rows: List[CorrRow] = []
    for ref in refs:
        row = CorrRow(ref)
        if peaks:
            lo = bisect.bisect_left(starts, ref.t_ns - pre_ns)
            if lo < len(peaks) and peaks[lo].t_start_ns <= ref.t_ns + post_ns:
                row.peak = peaks[lo]
                row.peak_dt_ns = peaks[lo].t_start_ns - ref.t_ns
        if stream is not None:
            st = stream.stats(ref.t_ns, ref.t_ns + post_ns)
            if st is not None and st.n_valid:
                row.window_max_ua, row.window_mean_ua, row.window_charge_uc = st.max_ua, st.mean_ua, st.charge_uc
        if log is not None and log.end > log.start:
            for seq in log.nearest_rows(ref.t_ns, k=log_k):
                r = log.get(seq)
                if r is not None and not (r.source_id == ref.source_id and r.t_ns == ref.t_ns and r.text == ref.label):
                    row.logs.append({"seq": seq, "t_ns": r.t_ns, "dt_ns": r.t_ns - ref.t_ns,
                                     "source_id": r.source_id, "text": r.text})
        rows.append(row)
    return rows
