"""Byte stream -> timestamped text lines for UART sources."""
from __future__ import annotations

import re
from typing import List, Tuple

from ..storage.log_store import FLAG_DECODE_ERR, FLAG_PARTIAL, FLAG_TRUNCATED

_ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")

Line = Tuple[int, str, int]      # (t_first_byte_ns, text, flags)


class LineAssembler:
    """Splits received bytes into lines and estimates when each line *started*.

    ``feed`` takes the arrival time of a read.  The line's timestamp is the
    estimated time its first byte left the target:  arrival time of the chunk
    minus the wire time of the bytes that followed it in the chunk.  This is
    closer to the firmware event than the time the terminator arrived (an
    80-character line at 115200 baud is ~7 ms long) but cannot correct USB-serial
    driver buffering - see the README on latency timers.
    """

    def __init__(self, eol: str = "auto", encoding: str = "utf-8", baudrate: int = 115200,
                 bits_per_char: float = 10.0, partial_flush_ms: int = 250,
                 max_line_bytes: int = 4096, strip_ansi: bool = True) -> None:
        self.eol = eol
        self.encoding = encoding
        self.byte_ns = bits_per_char / max(1, baudrate) * 1e9
        self.partial_flush_ns = int(partial_flush_ms * 1e6)
        self.max_line_bytes = max_line_bytes
        self.strip_ansi = strip_ansi
        self._buf = bytearray()
        self._t0 = 0              # estimated time of the first byte in _buf
        self._last_rx = 0
        self._skip_lf = False
        self._last_t = 0          # time given to the previous line: the lines of one source never go back in time

    def reset(self) -> None:
        self._buf.clear()
        self._skip_lf = False
        self._last_t = 0

    def feed(self, data: bytes, arrival_ns: int, exact_first_ns: bool = False) -> List[Line]:
        """Split ``data`` into lines.

        ``arrival_ns`` is the time the read was handed over - the arrival of the chunk's *last* byte - so a line's
        timestamp is the estimated time its first byte left the target (chunk arrival minus the wire time of the bytes
        after it).  An Otii 3 core event is different: it is timestamped by the core itself and holds exactly one line,
        so its time already *is* the line's time.  Pass ``exact_first_ns=True`` then and ``arrival_ns`` is taken as the
        time of the chunk's **first** byte instead (no back-dating, which would otherwise move a long line earlier than
        a short one that followed it)."""
        out: List[Line] = []
        if not data:
            return out
        L = len(data)
        self._last_rx = arrival_ns
        for pos, b in enumerate(data):
            if self._skip_lf:
                self._skip_lf = False
                if b == 0x0A and self.eol in ("auto",):
                    continue
            term = False
            if self.eol == "auto":
                term = b in (0x0A, 0x0D)
                if b == 0x0D:
                    self._skip_lf = True
            elif self.eol == "lf":
                term = b == 0x0A
            elif self.eol == "cr":
                term = b == 0x0D
            elif self.eol == "crlf":
                term = b == 0x0A and len(self._buf) > 0 and self._buf[-1] == 0x0D
            if term:
                if self.eol == "crlf":
                    self._buf.pop()          # drop the CR
                elif self.eol == "lf" and self._buf and self._buf[-1] == 0x0D:
                    self._buf.pop()
                self._emit(out, 0)
                continue
            if not self._buf:
                self._t0 = int(arrival_ns + pos * self.byte_ns) if exact_first_ns else int(arrival_ns - (L - pos) * self.byte_ns)
            self._buf.append(b)
            if len(self._buf) >= self.max_line_bytes:
                self._emit(out, FLAG_TRUNCATED)
        return out

    def flush_idle(self, now_ns: int) -> List[Line]:
        """Emit an unterminated line after the idle timeout (prompts, partial writes)."""
        out: List[Line] = []
        if self._buf and self.partial_flush_ns > 0 and now_ns - self._last_rx >= self.partial_flush_ns:
            self._emit(out, FLAG_PARTIAL)
        return out

    def _emit(self, out: List[Line], flags: int) -> None:
        raw = bytes(self._buf)
        self._buf.clear()
        if self.strip_ansi:
            raw = _ANSI.sub(b"", raw)
        if not raw.strip():
            return
        try:
            text = raw.decode(self.encoding)
        except (UnicodeDecodeError, LookupError):
            text = raw.decode("utf-8", errors="replace")
            flags |= FLAG_DECODE_ERR
        # The start time of a line is an estimate (the chunk's arrival minus the wire time of what followed the line), and chunks that
        # a USB-serial driver hands over in a burst make a later line's estimate earlier than the previous line's. The log hub sorts by
        # time, so such a line would be put *before* the lines that really preceded it - rows of a long table swapped. Keep the order.
        self._last_t = max(self._t0, self._last_t)
        out.append((self._last_t, text.rstrip("\r\n"), flags))
