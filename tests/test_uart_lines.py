"""The lines of one UART keep their order: the start time of a line is an estimate, and a USB-serial driver that hands data over in bursts must
not make a later line earlier than the one before it (the log hub sorts by time, so rows of a long table - an echo dump - were swapped)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.devices.uart_lines import LineAssembler  # noqa: E402


def _table(rows: int = 40) -> list:
    return [f"row{i} " + " ".join(str(100 + i) for _ in range(8)) for i in range(rows)]


def _feed(chunks, arrivals, **kw):
    asm = LineAssembler("auto", "utf-8", 921600, 10.0, **kw)
    out = []
    for chunk, t in zip(chunks, arrivals):
        out += asm.feed(chunk, t)
    return out


def test_lines_handed_over_in_a_burst_never_go_back_in_time():
    data = "".join(r + "\r\n" for r in _table()).encode()
    # a small read, then one 400 bytes long that was waiting in the driver, 1 ms later: its first lines would be dated before the previous read
    out = _feed([data[:60], data[60:460], data[460:]], [1_000_000_000, 1_001_000_000, 1_002_000_000])
    times = [t for t, _text, _flags in out]
    assert [text for _t, text, _f in out] == _table() and times == sorted(times)


def test_one_assembler_keeps_the_order_across_many_odd_chunks():
    data = "".join(r + "\n" for r in _table(200)).encode()
    chunks, pos, size = [], 0, 7
    while pos < len(data):
        chunks.append(data[pos:pos + size])
        pos, size = pos + size, (size * 3 + 5) % 509 + 1
    out = _feed(chunks, [1_000_000_000 + i * 100_000 for i in range(len(chunks))])          # reads 0.1 ms apart, however long they are
    times = [t for t, _text, _flags in out]
    assert len(out) == 200 and times == sorted(times)


def test_reset_starts_the_clock_again():
    asm = LineAssembler("auto", "utf-8", 921600)
    assert asm.feed(b"a\n", 5_000_000_000)[0][0] >= 5_000_000_000 - 100_000
    asm.reset()
    assert asm.feed(b"b\n", 1_000_000_000)[0][0] < 2_000_000_000
