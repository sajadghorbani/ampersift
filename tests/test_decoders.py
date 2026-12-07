import numpy as np
import pytest

from app.analysis.decoders import DECODERS, DecodeError, KIND_DECODED, decode_uart, register_decoder
from app.storage.power_stream import PowerStream

RATE = 100_000.0
DT = 1e9 / RATE


def uart_waveform(data: bytes, baud: int, *, lead=2000, idle_bits=30, parity="N", stop=1, invert=False, flip_stop_of=None):
    spb = RATE / baud
    bits_total = []
    for n, byte in enumerate(data):
        bits = [0] + [(byte >> k) & 1 for k in range(8)]
        if parity != "N":
            ones = bin(byte).count("1")
            bits.append(ones % 2 if parity == "E" else 1 - ones % 2)
        bits += [1] * stop if flip_stop_of != n else [0] * stop
        bits_total.append(bits)
    wave = [np.ones(lead)]
    for bits in bits_total:
        n = int(round(len(bits) * spb))
        idx = (np.arange(n) / spb).astype(int)
        wave.append(np.asarray(bits)[np.minimum(idx, len(bits) - 1)].astype(float))
        wave.append(np.ones(int(idle_bits * 0.1 * spb)))        # short gap inside a message
    wave.append(np.ones(int(40 * spb)))
    w = np.concatenate(wave)
    if invert:
        w = 1 - w
    return (w.astype(np.uint8) << 1)                            # logic channel 1


def stream_with(logic):
    s = PowerStream("p", "P", RATE, retention_s=60, with_logic=True)
    s.begin_run(0)
    s.append(np.full(len(logic), 5.0, np.float32), logic, 1_000_000)
    return s


@pytest.mark.parametrize("baud", [2400, 9600, 19200])
def test_uart_decoder_recovers_text(baud):
    s = stream_with(uart_waveform(b"Hello, PPK2!", baud))
    evs = decode_uart(s, 1, *s.time_range(), baud=baud)
    assert len(evs) == 1 and evs[0].kind == KIND_DECODED
    assert bytes.fromhex(evs[0].data["bytes"]) == b"Hello, PPK2!" and evs[0].data["errors"] == 0
    # timestamp is the start of the first start-bit on the shared timeline
    assert evs[0].t_ns == pytest.approx(1_000_000 + 2000 * DT, abs=2 * DT)


def test_uart_decoder_parity_framing_and_inversion():
    s = stream_with(uart_waveform(b"OK", 9600, parity="E", stop=2))
    ev = decode_uart(s, 1, *s.time_range(), baud=9600, parity="E", stop=2)[0]
    assert bytes.fromhex(ev.data["bytes"]) == b"OK" and ev.data["errors"] == 0
    # wrong parity setting is detected, not silently accepted
    bad = decode_uart(s, 1, *s.time_range(), baud=9600, parity="O", stop=2)[0]
    assert bad.data["errors"] == 2
    s2 = stream_with(uart_waveform(b"Hi", 9600, invert=True))
    assert bytes.fromhex(decode_uart(s2, 1, *s2.time_range(), baud=9600, invert=True)[0].data["bytes"]) == b"Hi"
    s3 = stream_with(uart_waveform(b"AB", 9600, flip_stop_of=1))
    assert decode_uart(s3, 1, *s3.time_range(), baud=9600)[0].data["errors"] == 1      # framing error on 'B'


def test_baud_rates_the_capture_cannot_resolve_are_refused():
    s = stream_with(uart_waveform(b"x", 9600))
    with pytest.raises(DecodeError, match="too fast"):
        decode_uart(s, 1, *s.time_range(), baud=115200)


def test_decoder_registry_is_extensible():
    @register_decoder("dummy", "test", {})
    def dummy(stream, channel, t0, t1):
        return []
    assert "uart" in DECODERS and "dummy" in DECODERS
    del DECODERS["dummy"]
