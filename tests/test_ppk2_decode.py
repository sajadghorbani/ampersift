"""The numpy decoder must agree with the installed ppk2-api-python library."""
import numpy as np
import pytest

from app.devices.ppk2_decode import Calibration, Ppk2Decoder, encode_frames

ppk2_api = pytest.importorskip("ppk2_api.ppk2_api")


def fake_api(modifiers=None, vdd=3300):
    """A PPK2_API instance without a serial port (state copied from __init__)."""
    api = ppk2_api.PPK2_API.__new__(ppk2_api.PPK2_API)
    api.ser = None
    api.modifiers = modifiers or {
        "Calibrated": None,
        "R": {"0": 1031.64, "1": 101.65, "2": 10.15, "3": 0.94, "4": 0.043},
        "GS": {str(i): 1 for i in range(5)}, "GI": {str(i): 1 for i in range(5)},
        "O": {str(i): 0 for i in range(5)}, "S": {str(i): 0 for i in range(5)},
        "I": {str(i): 0 for i in range(5)}, "UG": {str(i): 1 for i in range(5)},
        "HW": None, "IA": None,
    }
    api.vdd_low, api.vdd_high, api.current_vdd = 800, 5000, vdd
    api.adc_mult = 1.8 / 163840
    api.MEAS_ADC = api._generate_mask(14, 0)
    api.MEAS_RANGE = api._generate_mask(3, 14)
    api.MEAS_LOGIC = api._generate_mask(8, 24)
    api.mode = None
    api.rolling_avg = api.rolling_avg4 = api.prev_range = None
    api.consecutive_range_samples = 0
    api.spike_filter_alpha, api.spike_filter_alpha5, api.spike_filter_samples = 0.18, 0.06, 3
    api.after_spike = 0
    api.remainder = {"sequence": b"", "len": 0}
    return api


def random_modifiers(rng):
    f = lambda lo, hi: {str(i): float(rng.uniform(lo, hi)) for i in range(5)}
    return {
        "Calibrated": None,
        "R": {"0": 1031.64 * rng.uniform(.98, 1.02), "1": 101.65 * rng.uniform(.98, 1.02),
              "2": 10.15 * rng.uniform(.98, 1.02), "3": 0.94 * rng.uniform(.98, 1.02),
              "4": 0.043 * rng.uniform(.98, 1.02)},
        "GS": f(-0.5, 0.5), "GI": f(0.97, 1.03), "O": f(0, 60), "S": f(-1e-6, 1e-6),
        "I": f(-2e-8, 2e-8), "UG": f(0.97, 1.03), "HW": None, "IA": None,
    }


def make_raw(rng, n, *, with_ranges=True, range_stay=1):
    """Synthetic frames: random ADC, sticky ranges with frequent changes, counter, logic."""
    adc = rng.integers(0, 16384, n).astype(np.uint32)
    if with_ranges:
        r = np.repeat(rng.integers(0, 5, n // range_stay + 1), range_stay)[:n]
        # also include out-of-spec range values 5..7 that the library clamps to 4
        r = np.where(rng.random(n) < 0.01, rng.integers(5, 8, n), r)
    else:
        r = np.zeros(n, dtype=np.int64)
    ctr = (np.arange(n) & 0x3F).astype(np.uint32)
    lg = rng.integers(0, 256, n).astype(np.uint32)
    return (adc | (r.astype(np.uint32) << 14) | (ctr << 18) | (lg << 24)).astype("<u4")


@pytest.mark.parametrize("seed,stay", [(1, 1), (2, 3), (3, 40), (4, 5000)])
@pytest.mark.parametrize("spike", [True, False])
def test_decoder_matches_library_across_chunks(seed, stay, spike):
    rng = np.random.default_rng(seed)
    mods = random_modifiers(rng)
    api = fake_api(mods, vdd=3300)
    raw = make_raw(rng, 30_000, range_stay=stay)
    buf = raw.tobytes()

    # reference: library, fed in frame-aligned chunks of random size
    ref_i, ref_bits = [], []
    pos = 0
    cuts = []
    while pos < len(raw):
        step = int(rng.integers(1, 2500))
        cuts.append((pos, min(len(raw), pos + step)))
        pos += step
    if not spike:
        api.spike_filter_samples = 0
    # The stock library has no switch to disable the spike filter, so only compare the
    # filtered path against it; the unfiltered path is checked against its own formula below.
    if spike:
        for a, b in cuts:
            s, bits = api.get_samples(buf[a * 4:b * 4])
            ref_i.extend(s)
            ref_bits.extend(bits)
        dec = Ppk2Decoder(Calibration.from_api(api), spike_filter=True)
        got_i, got_bits = [], []
        for a, b in cuts:
            r = dec.decode(buf[a * 4:b * 4])
            got_i.append(r.current_ua)
            got_bits.append(r.logic)
        got_i = np.concatenate(got_i).astype(np.float64)
        got_bits = np.concatenate(got_bits)
        ref_i = np.array(ref_i)
        assert len(got_i) == len(ref_i) == len(raw)
        # float32 output vs float64 library: compare at float32 resolution
        np.testing.assert_allclose(got_i, ref_i, rtol=2e-6, atol=1e-3)
        assert np.array_equal(got_bits, np.array(ref_bits, dtype=np.uint8))
    else:
        dec = Ppk2Decoder(Calibration.from_api(api), spike_filter=False)
        r = dec.decode(buf)
        # direct per-sample evaluation of the calibration polynomial
        rr = np.minimum((raw >> 14) & 7, 4).astype(int)
        adc = (raw & 0x3FFF).astype(np.float64) * 4
        cal = Calibration.from_api(api)
        rwg = (adc - cal.O[rr]) * (cal.adc_mult / cal.R[rr])
        want = cal.UG[rr] * (rwg * (cal.GS[rr] * rwg + cal.GI[rr]) + (cal.S[rr] * 3.3 + cal.I[rr])) * 1e6
        np.testing.assert_allclose(r.current_ua, want, rtol=2e-6, atol=1e-3)


def test_decoder_state_continues_across_calls_like_one_big_call():
    rng = np.random.default_rng(9)
    api = fake_api(random_modifiers(rng))
    buf = make_raw(rng, 20_000, range_stay=2).tobytes()
    one = Ppk2Decoder(Calibration.from_api(api)).decode(buf).current_ua
    d = Ppk2Decoder(Calibration.from_api(api))
    parts = [d.decode(buf[a * 4:b * 4]).current_ua for a, b in ((0, 1), (1, 2), (2, 7), (7, 4000), (4000, 20000))]
    np.testing.assert_allclose(np.concatenate(parts), one, rtol=1e-9)


def test_stock_library_misbehaves_on_empty_buffer_which_our_reader_avoids():
    """Documents why the adapter never forwards empty reads to get_samples()."""
    api = fake_api()
    samples, bits = api.get_samples(b"")
    assert len(samples) == 1            # a phantom sample is invented from an empty read


def test_decode_rejects_partial_frames():
    d = Ppk2Decoder(Calibration.ideal())
    with pytest.raises(ValueError):
        d.decode(b"\x00\x01\x02")
    assert len(d.decode(b"").current_ua) == 0


def test_encode_decode_roundtrip_within_adc_resolution():
    cal = Calibration.ideal()
    cur = np.concatenate([np.full(200, 2.5), np.full(200, 900.0), np.full(200, 30_000.0),
                          np.full(200, 0.0), np.full(200, 250_000.0)]).astype(np.float32)
    lg = (np.arange(len(cur)) % 256).astype(np.uint8)
    buf, _ = encode_frames(cur, lg, cal)
    r = Ppk2Decoder(cal, spike_filter=False).decode(buf)
    # worst-case quantisation: 4 counts * adc_mult / R per LSB in the finest range
    lsb_ua = 4 * cal.adc_mult / cal.R[0] * 1e6
    assert np.max(np.abs(r.current_ua[:200] - cur[:200])) <= lsb_ua
    np.testing.assert_allclose(r.current_ua[200:], cur[200:], rtol=0.01, atol=lsb_ua * 12)
    assert np.array_equal(r.logic, lg)


def test_counter_is_trusted_only_after_it_is_observed_counting():
    cal = Calibration.ideal()
    # firmware that leaves the counter bits at zero -> never trusted, no phantom drops
    z = (np.arange(2000, dtype=np.uint32) & 0x3FFF).astype("<u4").tobytes()
    d = Ppk2Decoder(cal)
    r = d.decode(z)
    assert d.counter_status == "unavailable" and r.gaps == []

    # firmware with a real counter -> verified, and a gap of exactly 5 lost samples is reported
    cur = np.full(3000, 100.0, np.float32)
    buf, _ = encode_frames(cur, None, cal)
    frames = np.frombuffer(buf, dtype="<u4")
    d = Ppk2Decoder(cal, spike_filter=False)
    assert d.decode(frames[:1000].tobytes()).gaps == []
    assert d.counter_status == "verified"
    r = d.decode(frames[1005:2000].tobytes())          # samples 1000..1004 vanished
    assert r.gaps == [(0, 5)]
    assert d.decode(frames[2000:].tobytes()).gaps == []
