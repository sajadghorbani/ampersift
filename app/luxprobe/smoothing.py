"""Temporal smoothing of the values LuxProbe reads: a camera frame can be wrong now and then (a hand passing, a segment lost to a reflection);
the property should not jump for it.

``ValueFilter`` works per output: a *median* of the last ``n`` numbers, a *majority vote* of the last ``n`` texts / states, or a *debounce*
(``hysteresis``: the output changes only when a different value has been read ``n`` times in a row). Readings that are not valid are not
fed in; the filter keeps its last output.
"""
from __future__ import annotations

from collections import Counter, deque
from typing import Any, Deque, Optional

import numpy as np

KINDS = ("none", "median", "mode", "hysteresis")


def default_kind(output_type: str) -> str:
    """What ``auto`` means for an output type: numbers use a median, everything else a majority vote."""
    return "median" if output_type == "number" else "mode"


class ValueFilter:
    def __init__(self, kind: str, n: int = 3) -> None:
        if kind not in KINDS:
            raise ValueError(f"smoothing is one of {', '.join(KINDS)} (not {kind!r})")
        self.kind, self.n = kind, max(1, int(n))
        self._values: Deque[Any] = deque(maxlen=self.n)
        self.output: Any = None
        self._candidate: Any = None
        self._count = 0

    def reset(self) -> None:
        self._values.clear()
        self.output = None
        self._candidate, self._count = None, 0

    def update(self, value: Any) -> Any:
        """Feed one reading (None when there was no valid one) and return the filtered output."""
        if value is None:
            return self.output
        if self.kind == "none" or self.n == 1:
            self.output = value
            return value
        if self.kind == "hysteresis":
            if self.output is None:
                self.output = value
            elif value == self.output:
                self._candidate, self._count = None, 0
            elif value == self._candidate:
                self._count += 1
                if self._count >= self.n:
                    self.output, self._candidate, self._count = value, None, 0
            else:
                self._candidate, self._count = value, 1
            return self.output
        self._values.append(value)
        if self.kind == "median" and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in self._values):
            self.output = float(np.median(np.array(self._values, dtype=np.float64)))
        else:
            counts = Counter(self._values)
            top = max(counts.values())
            self.output = value if counts[value] == top else next(v for v in reversed(self._values) if counts[v] == top)
        return self.output


def make_filter(kind: str, n: int, output_type: str) -> Optional[ValueFilter]:
    """The filter of one output (``auto`` resolved by its type)."""
    return ValueFilter(default_kind(output_type) if kind == "auto" else kind, n)
