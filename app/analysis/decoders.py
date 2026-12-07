"""Digital protocol decoders for logic channels - an extension point.

A decoder is a function ``fn(stream, channel, t0_ns, t1_ns, **params) -> list[Event]`` registered
with :func:`register_decoder`.  New protocols (I2C, SPI, 1-Wire, ...) are added by writing such a
function; the Events panel lists whatever is registered.

Shipped reference decoder: asynchronous serial (UART) on a logic input.  The PPK2 samples logic at
its current-sample rate (100 kSa/s), so usable baud rates are limited to about 25 kBd (>= 4 samples
per bit); the decoder refuses faster rates instead of returning garbage.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List

import numpy as np

from ..core.events import Event
from ..storage.power_stream import PowerStream

KIND_DECODED = "decoded"


@dataclass
class Decoder:
    name: str
    description: str
    params: Dict[str, tuple]            # name -> (default, help)
    fn: Callable[..., List[Event]] = field(repr=False, default=None)


DECODERS: Dict[str, Decoder] = {}


def register_decoder(name: str, description: str, params: Dict[str, tuple]):
    def deco(fn):
        DECODERS[name] = Decoder(name, description, params, fn)
        return fn
    return deco


class DecodeError(ValueError):
    pass


@register_decoder("uart", "Asynchronous serial (UART) on one logic channel",
                  {"baud": (9600, "bit rate"), "bits": (8, "data bits 5-8"), "parity": ("N", "N, E or O"),
                   "stop": (1, "stop bits 1 or 2"), "invert": (False, "idle-low line (RS-232 levels inverted)"),
                   "gap_bits": (20, "bit times of silence that end a text burst")})
def decode_uart(stream: PowerStream, channel: int, t0_ns: float, t1_ns: float, *, baud: int = 9600, bits: int = 8,
                parity: str = "N", stop: int = 1, invert: bool = False, gap_bits: int = 20,
                max_samples: int = 50_000_000) -> List[Event]:
    if not stream.with_logic:
        raise DecodeError("this device has no logic data")
    spb = stream.rate_hz / baud
    if spb < 4.0:
        raise DecodeError(f"{baud} baud is too fast for a {stream.rate_hz / 1000:.0f} kSa/s logic capture "
                          f"({spb:.1f} samples/bit; need >= 4)")
    events: List[Event] = []
    bit = 1 << channel
    with stream.lock:
        ranges = list(stream._runs_in(t0_ns, t1_ns))
    for _ri, run, i0, i1 in ranges:
        if i1 - i0 > max_samples:
            raise DecodeError("window too long for protocol decoding; select a shorter range")
        lg = stream.read_logic_idx(i0, i1)
        if lg is None or len(lg) < 4 * spb:
            continue
        base = max(i0, stream.logic.start)
        v = ((lg & bit) != 0)
        if invert:
            v = ~v
        falls = np.flatnonzero(v[:-1] & ~v[1:]) + 1           # idle(1) -> start(0)
        frame_len = (1 + bits + (0 if parity == "N" else 1) + stop) * spb
        pos = 0
        burst: List[tuple] = []
        last_end = -1e18
        for f in falls:
            if f < pos:
                continue
            last = f + frame_len
            if last >= len(v):
                break
            # centre of the start bit must still be low
            if v[int(f + spb / 2)]:
                continue
            val, ones = 0, 0
            for k in range(bits):
                b = bool(v[int(f + spb * (1.5 + k))])
                ones += b
                val |= int(b) << k
            perr = False
            idx = bits
            if parity != "N":
                pb = bool(v[int(f + spb * (1.5 + bits))])
                perr = ((ones + pb) % 2 == 1) if parity == "E" else ((ones + pb) % 2 == 0)
                idx += 1
            ferr = not bool(v[int(f + spb * (1.5 + idx))])
            t = float(run.index_to_time(base + f, stream.dt_ns))
            if burst and (f - last_end) > gap_bits * spb:
                events.append(_burst_event(burst, stream, baud, bits, stop))
                burst = []
            burst.append((t, val, perr, ferr))
            last_end = f + frame_len
            pos = int(f + frame_len - spb / 2)
        if burst:
            events.append(_burst_event(burst, stream, baud, bits, stop))
    return events


def _burst_event(burst: List[tuple], stream: PowerStream, baud: int = 9600, bits: int = 8, stop: int = 1) -> Event:
    data = bytes(b[1] for b in burst)
    text = data.decode("ascii", errors="replace")
    printable = "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in text)
    errs = sum(1 for b in burst if b[2] or b[3])
    return Event(t_ns=int(burst[0][0]), t_end_ns=int(burst[-1][0] + (1 + bits + stop) * 1e9 / baud), kind=KIND_DECODED,
                 label=printable, source_id=stream.source_id, color="#38d9d9",
                 data={"bytes": data.hex(), "errors": errs, "protocol": "uart"})
