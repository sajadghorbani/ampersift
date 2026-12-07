"""Digital (logic) channel analysis: edge detection and correlation.

The PPK2 sample frame carries 8 logic input bits (D0..D7) alongside every current
sample, so logic and current share one time base by construction.  Edge search
uses the per-block AND/OR summaries to skip steady stretches and only scans raw
samples in blocks where the channel actually toggles.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional

import numpy as np

from ..core.events import KIND_EDGE, Event
from ..storage.power_stream import PowerStream
from ..storage.pyramid import BASE_BLOCK


@dataclass
class Edge:
    t_ns: int
    channel: int
    rising: bool
    idx: int
    run: int

    def to_event(self, source_id: str, name: str = "") -> Event:
        label = f"{name or 'D' + str(self.channel)} {'rising' if self.rising else 'falling'}"
        return Event(t_ns=self.t_ns, kind=KIND_EDGE, label=label, source_id=source_id,
                     data={"channel": self.channel, "rising": self.rising})


@dataclass
class EdgeResult:
    edges: List[Edge]
    unresolved_blocks: int = 0       # toggling blocks whose raw samples are no longer retained
    truncated: bool = False          # stopped at ``limit``


def find_edges(stream: PowerStream, channel: int, t0_ns: float, t1_ns: float, *, rising: bool = True,
               falling: bool = True, limit: int = 200_000,
               cancel: Optional[Callable[[], bool]] = None) -> EdgeResult:
    if not stream.with_logic or not (0 <= channel < 8):
        return EdgeResult([])
    bit = 1 << channel
    B = BASE_BLOCK
    edges: List[Edge] = []
    unresolved = 0
    with stream.lock:
        ranges = list(stream._runs_in(t0_ns, t1_ns))
    for ri, run, i0, i1 in ranges:
        raw_lo = max(stream.raw.start, i0)
        s, e = stream.level_range(0)
        b0 = max(i0 // B, s)
        b1 = min(-(-i1 // B), e)
        if b1 <= b0:
            continue
        step = 1 << 20
        carry_state: Optional[tuple] = None        # (idx_of_next_block_start, const_value) of previous const block
        found: List[int] = []                      # sample indices e where bit(e-1) != bit(e)
        for c0 in range(b0, b1, step):
            if cancel is not None and cancel():
                return EdgeResult(sorted(edges, key=lambda x: x.t_ns), unresolved, False)
            c1 = min(b1, c0 + step)
            c0, f = stream.read_level_fields(0, ("lo", "hi"), c0, c1)   # consistent snapshot; c0 = first block read
            if len(f["lo"]) == 0:
                continue
            lo = (f["lo"] & bit) != 0                                 # high in every sample
            hi = (f["hi"] & bit) != 0                                 # high in some sample
            c1 = c0 + len(lo)
            toggled = hi & ~lo
            const_val = lo                                            # valid where not toggled
            # boundary edges between consecutive constant blocks (and across chunk seams)
            nonc = ~toggled
            idxs = np.arange(c0, c1)
            if len(lo) > 1:
                m = nonc[1:] & nonc[:-1] & (const_val[1:] != const_val[:-1])
                for j in np.flatnonzero(m):
                    found.append(int(idxs[j + 1]) * B)
            if carry_state is not None and nonc[0] and carry_state[1] != bool(const_val[0]):
                found.append(c0 * B)
            carry_state = (c1 * B, bool(const_val[-1])) if nonc[-1] else None
            # toggling blocks: scan raw with one sample of overlap on each side
            for j in np.flatnonzero(toggled):
                blk = int(idxs[j])
                a, b = max(blk * B - 1, i0), min((blk + 1) * B + 1, i1)
                if a < raw_lo:
                    unresolved += 1
                    continue
                cur = stream.read_raw_idx(a, b)
                lg = stream.read_logic_idx(a, b)
                if lg is None or len(lg) < 2:
                    continue
                v = (lg & bit) != 0
                ok = np.isfinite(cur)
                d = np.flatnonzero((v[1:] != v[:-1]) & ok[1:] & ok[:-1]) + 1
                found.extend(int(a + k) for k in d)
        if not found:
            continue
        arr = np.unique(np.array(found, dtype=np.int64))
        arr = arr[(arr > i0) & (arr < i1)]
        # direction and validity (not adjacent to a lost sample) from raw where retained
        for k in arr:
            k = int(k)
            if k - 1 < stream.raw.start or k >= stream.raw.end:
                unresolved += 1                # edge known from block summaries, direction/time not recoverable
                continue
            lg = stream.read_logic_idx(k - 1, k + 1)
            cur = stream.read_raw_idx(k - 1, k + 1)
            if lg is None or len(lg) < 2 or not np.isfinite(cur).all():
                continue
            is_rise = bool(lg[1] & bit) and not bool(lg[0] & bit)
            is_fall = bool(lg[0] & bit) and not bool(lg[1] & bit)
            if (is_rise and rising) or (is_fall and falling):
                edges.append(Edge(int(run.index_to_time(k, stream.dt_ns)), channel, is_rise, k, ri))
                if len(edges) >= limit:
                    return EdgeResult(sorted(edges, key=lambda x: x.t_ns), unresolved, True)
    return EdgeResult(sorted(edges, key=lambda x: x.t_ns), unresolved, False)
