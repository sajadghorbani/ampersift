"""Fixed-capacity numpy ring buffers addressed by *absolute* index.

Absolute indices keep growing forever; only the last ``capacity`` elements are
retained.  Memory use is constant by construction, which is what bounds the
live buffers during very long acquisitions.

Not internally synchronised - owners hold a lock around append/read.
"""
from __future__ import annotations

import numpy as np


class RingArray:
    __slots__ = ("buf", "cap", "end")

    def __init__(self, capacity: int, dtype) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self.buf = np.zeros(int(capacity), dtype=dtype)
        self.cap = int(capacity)
        self.end = 0  # absolute index one past the newest element

    @property
    def start(self) -> int:
        return max(0, self.end - self.cap)

    @property
    def dtype(self):
        return self.buf.dtype

    def __len__(self) -> int:
        return self.end - self.start

    def append(self, arr: np.ndarray) -> None:
        n = len(arr)
        if n == 0:
            return
        if n >= self.cap:
            tail = arr[n - self.cap:]
            pos = (self.end + n - self.cap) % self.cap   # physical slot of the oldest kept element
            self.buf[pos:] = tail[: self.cap - pos]
            self.buf[:pos] = tail[self.cap - pos:]
            self.end += n
            return
        pos = self.end % self.cap
        first = min(n, self.cap - pos)
        self.buf[pos:pos + first] = arr[:first]
        if first < n:
            self.buf[:n - first] = arr[first:]
        self.end += n

    def fill(self, n: int, value) -> None:
        """Append ``n`` copies of ``value`` without allocating n elements at once."""
        step = 1 << 20
        while n > 0:
            m = min(n, step, self.cap)
            self.append(np.full(m, value, dtype=self.buf.dtype))
            n -= m

    def read(self, i0: int, i1: int) -> np.ndarray:
        """Copy of elements [i0, i1) clipped to the retained range."""
        i0 = max(int(i0), self.start)
        i1 = min(int(i1), self.end)
        if i1 <= i0:
            return self.buf[:0].copy()
        n = i1 - i0
        a = i0 % self.cap
        if a + n <= self.cap:
            return self.buf[a:a + n].copy()
        return np.concatenate((self.buf[a:], self.buf[:a + n - self.cap]))

    def last(self, n: int) -> np.ndarray:
        return self.read(self.end - n, self.end)


class GrowArray:
    """Append-only array with amortised doubling and optional head trimming."""

    def __init__(self, dtype, initial: int = 1024) -> None:
        self._buf = np.zeros(initial, dtype=dtype)
        self._n = 0
        self.offset = 0  # absolute index of element 0 (grows when trimmed)

    @property
    def start(self) -> int:
        return self.offset

    @property
    def end(self) -> int:
        return self.offset + self._n

    def __len__(self) -> int:
        return self._n

    def append(self, arr) -> None:
        arr = np.atleast_1d(arr)
        need = self._n + len(arr)
        if need > len(self._buf):
            nb = np.zeros(max(need, len(self._buf) * 2), dtype=self._buf.dtype)
            nb[:self._n] = self._buf[:self._n]
            self._buf = nb
        self._buf[self._n:need] = arr
        self._n = need

    def view(self) -> np.ndarray:
        return self._buf[:self._n]

    def trim_head(self, k: int) -> None:
        k = max(0, min(int(k), self._n))
        if k:
            self._buf[:self._n - k] = self._buf[k:self._n].copy()
            self._n -= k
            self.offset += k

    def read(self, i0: int, i1: int) -> np.ndarray:
        i0 = max(int(i0), self.start) - self.offset
        i1 = min(int(i1), self.end) - self.offset
        if i1 <= i0:
            return self._buf[:0].copy()
        return self._buf[i0:i1].copy()
