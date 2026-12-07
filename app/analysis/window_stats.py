"""Summary statistics of readings over a window: the single implementation behind the Signal Statistics card, ``ChannelData.stats`` and the
selection read-outs of every chart."""
from __future__ import annotations

from typing import Dict, Optional

import numpy as np


def window_stats(t, v, lo=None, hi=None) -> Optional[Dict[str, float]]:
    """n, last, min, max, mean, std, rms, median, pkpk and rate of readings ``v`` at times ``t`` (seconds); NaN readings are left out.
    ``lo`` / ``hi`` (a decimated envelope) give the true extremes. None when no reading is left."""
    t, v = np.asarray(t, dtype=np.float64), np.asarray(v, dtype=np.float64)
    ok = np.isfinite(v)
    if not ok.any():
        return None
    t, v = t[ok], v[ok]
    vmin = float(np.nanmin(np.asarray(lo, dtype=np.float64)[ok])) if lo is not None else float(v.min())
    vmax = float(np.nanmax(np.asarray(hi, dtype=np.float64)[ok])) if hi is not None else float(v.max())
    span = float(t[-1] - t[0]) if len(t) > 1 else 0.0
    return {"n": float(len(v)), "last": float(v[-1]), "min": vmin, "max": vmax, "mean": float(v.mean()), "std": float(v.std()),
            "rms": float(np.sqrt(np.mean(v * v))), "median": float(np.median(v)), "pkpk": vmax - vmin,
            "rate": (len(v) - 1) / span if span > 0 else 0.0}
