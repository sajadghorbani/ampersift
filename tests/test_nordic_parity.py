"""The decoder, the calibration parsing and the supply-voltage handling agree with Nordic's Power Profiler app.

Real data: ``tests/data/ppk2_real_metadata.txt`` is the calibration text of the attached PPK2 and ``ppk2_real_idle.bin`` is
40,000 samples it streamed in ampere mode (captured read-only). Everything else is synthetic and exercises range switches.
"""
import math
from pathlib import Path

import numpy as np
import pytest

from app.devices.ppk2_decode import DEFAULT_MODIFIERS, Calibration, Ppk2Decoder
from app.devices.sim import SimPpk2Transport
from app.devices.specs import Ppk2Params, SimParams
from app.devices.transports import Ppk2Transport
from nordic_reference import NordicReference
from test_ppk2_decode import fake_api, make_raw, random_modifiers

ppk2_api = pytest.importorskip("ppk2_api.ppk2_api")
DATA = Path(__file__).parent / "data"
META = (DATA / "ppk2_real_metadata.txt").read_text(encoding="utf-8")
REAL = np.frombuffer((DATA / "ppk2_real_idle.bin").read_bytes(), dtype="<u4")


def library_parsed(text: str):
    api = fake_api()
    api._parse_metadata(text)
    return api


def arrays(cal: Calibration):
    return {"r": cal.R, "gs": cal.GS, "gi": cal.GI, "o": cal.O, "s": cal.S, "i": cal.I, "ug": cal.UG}


# ------------------------------------------------------------------------------------------------ metadata
def test_real_device_calibration_is_read_identically_by_nordic_rules_the_library_and_this_project():
    ref = NordicReference(META)
    lib = library_parsed(META)
    mine_text = Calibration.from_metadata_text(META)
    mine_lib = Calibration.from_modifiers(lib.modifiers, lib.adc_mult, 3300)
    for cal in (mine_text, mine_lib):
        for key, arr in arrays(cal).items():
            assert list(arr) == pytest.approx(ref.mod[key], rel=0, abs=0), key           # bit-identical, not just close
        assert cal.substituted == []                                                      # this unit reports no -nan / zero entries
    assert lib.modifiers["R"]["0"] == pytest.approx(1003.8978881835938)
    assert "Calibrated: 0" in META and "VDD: 3300" in META and "HW: 15732" in META       # what the device says about itself
    assert ref.mod["gs"][0] == pytest.approx(1e-19)                                       # tiny but non-zero: it is kept, not defaulted


def test_missing_nan_and_zero_entries_fall_back_to_the_defaults_exactly_like_nordics_app():
    text = ("Calibrated: 0\nR0: 1003.9\nR1: 0.00000000000000000000\nR2: -nan\nR3: 0.96\nR4: 0.0569\n"
            "GS0: -nan\nGS1: 85.0\nGS2: 0.00000000000000000000\nGS3: 2.07\nGS4: 0.0589\n"
            "GI0: 1.0\nGI1: 0.97\nGI2: 0.96\nGI3: -nan\nGI4: 0.0\n"
            "O0: 98.7\nO1: -nan\nO2: 55.3\nO3: 0.0\nO4: 75.0\n"
            "S0: 0.0\nS1: 0.0\nS2: 0.0\nS3: 0.0\nS4: 0.0\nI0: 0.0\nI1: 0.0\nI2: 0.0\nI3: 0.0\nI4: 0.0\n"
            "UG0: 1.0\nUG1: 0.0\nUG2: 1.0\nUG3: 1.0\nUG4: 1.0\nEND\n")
    ref = NordicReference(text)
    mine = Calibration.from_metadata_text(text)
    for key, arr in arrays(mine).items():
        assert list(arr) == ref.mod[key], key
    assert ref.mod["r"][1] == DEFAULT_MODIFIERS["R"][1] and ref.mod["gs"][0] == 1 and ref.mod["gi"][4] == 1 and ref.mod["ug"][1] == 1
    # a "0" that equals the default (O, S, I) is not reported as a replacement; the others are, with the reason
    assert mine.substituted == ["R1 (0)", "R2 (-nan)", "GS0 (-nan)", "GS2 (0)", "GI3 (-nan)", "GI4 (0)", "O1 (-nan)", "UG1 (0)"]
    # the library on the same text would put NaN / 0 into the calibration (and NaN into every sample of that range)
    lib = library_parsed(text)
    assert math.isnan(lib.modifiers["R"]["2"]) or lib.modifiers["R"]["2"] != DEFAULT_MODIFIERS["R"][2]
    again = Calibration.from_modifiers(lib.modifiers, lib.adc_mult, 3300)                # ... so the transport routes it through ours
    for key, arr in arrays(again).items():
        assert list(arr) == ref.mod[key], key


def test_transport_reports_which_calibration_values_were_replaced():
    tr = Ppk2Transport(Ppk2Params(port="X"))
    api = fake_api()
    api._parse_metadata("R0: 1003.9\nR1: 101.6\nR2: 10.2\nR3: 0.96\nR4: 0.0569\nGS0: -nan\nEND\n")
    api.modifiers["HW"] = 1
    tr.cal = Calibration.from_api(api)
    assert tr.cal.substituted == ["GS0 (-nan)"]


# ------------------------------------------------------------------------------------------------ samples
def decode_mine(words, cal, spike=True):
    d = Ppk2Decoder(cal, spike_filter=spike)
    return d.decode(words.astype("<u4").tobytes())


def test_real_idle_samples_decode_identically_in_nordic_the_library_and_this_project():
    cal = Calibration.from_metadata_text(META, vdd_mv=3300)
    ref = NordicReference(META, 3300)
    ref.start_measuring()
    nordic = ref.decode(REAL)
    api = fake_api({"Calibrated": 0, **{k: {str(i): float(v) for i, v in enumerate(ref.mod[k.lower()])}
                                        for k in ("R", "GS", "GI", "O", "S", "I", "UG")}, "HW": None, "IA": None}, vdd=3300)
    lib_vals, lib_bits = api.get_samples(REAL.tobytes())
    mine = decode_mine(REAL, cal)
    assert len(REAL) == 40_000 and set(mine.ranges.tolist()) == {0}
    assert np.allclose(mine.current_ua, nordic, rtol=0, atol=2e-4)                      # float32 output vs Nordic's float64
    assert np.allclose(np.asarray(lib_vals, dtype=float), nordic, rtol=0, atol=1e-9)    # the library is exact
    assert np.array_equal(mine.logic, (REAL >> 24).astype(np.uint8)) and list(lib_bits[:50]) == list(mine.logic[:50])
    # the real samples are sane: idle noise of a few hundred nA around zero, both signs, counter incrementing by one
    assert -3.0 < float(mine.current_ua.min()) < 0 < float(mine.current_ua.max()) < 3.0
    assert abs(float(mine.current_ua.mean())) < 1.0
    ctr = ((REAL >> 18) & 0x3F).astype(int)
    assert bool((((ctr[1:] - ctr[:-1]) & 63) == 1).all())


@pytest.mark.parametrize("seed,stay", [(11, 1), (12, 2), (13, 7), (14, 60), (15, 4000)])
def test_synthetic_range_switching_matches_nordics_spike_filter_and_calibration(seed, stay):
    rng = np.random.default_rng(seed)
    mods = random_modifiers(rng)
    n = 20_000
    raw = make_raw(rng, n, range_stay=stay)
    api_ranges = (raw >> 14) & 7
    cal = Calibration.from_modifiers(mods, 1.8 / 163840, 3300)
    ref = NordicReference("", 3300)
    for key, k in (("R", "r"), ("GS", "gs"), ("GI", "gi"), ("O", "o"), ("S", "s"), ("I", "i"), ("UG", "ug")):
        ref.mod[k] = [float(mods[key][str(i)]) for i in range(5)]
    ref.start_measuring()
    nordic = ref.decode(raw)
    mine = decode_mine(raw, cal)
    bad = api_ranges >= 5                                  # corrupt range field: Nordic gives NaN, this project clamps to range 4
    assert bad.any()
    # (the spike filter's averages are stateful, so a NaN sample makes Nordic's later samples NaN as well: compare up to it)
    first_bad = int(np.argmax(bad)) if bad.any() else n
    assert first_bad > 0
    assert np.allclose(mine.current_ua[:first_bad], nordic[:first_bad], rtol=2e-6, atol=2e-4, equal_nan=True)
    # without corrupt range fields the two agree on every sample, across chunk boundaries as well
    clean = raw.copy()
    clean = np.where(((clean >> 14) & 7) >= 5, (clean & ~np.uint32(7 << 14)) | np.uint32(4 << 14), clean).astype("<u4")
    ref2 = NordicReference("", 3300)
    ref2.mod = {k: list(v) for k, v in ref.mod.items()}
    ref2.start_measuring()
    nordic2 = ref2.decode(clean)
    d = Ppk2Decoder(Calibration.from_modifiers(mods, 1.8 / 163840, 3300), spike_filter=True)
    parts, pos = [], 0
    while pos < len(clean):
        step = int(rng.integers(1, 3000))
        parts.append(d.decode(clean[pos:pos + step].tobytes()).current_ua)
        pos += step
    chunked = np.concatenate(parts)
    assert np.allclose(chunked, nordic2, rtol=2e-6, atol=2e-4)
    assert np.array_equal(decode_mine(clean, Calibration.from_modifiers(mods, 1.8 / 163840, 3300)).logic, (clean >> 24).astype(np.uint8))


def test_decoder_without_spike_filter_is_the_plain_calibration_formula():
    rng = np.random.default_rng(5)
    mods = random_modifiers(rng)
    raw = make_raw(rng, 3000, range_stay=3)
    raw = np.where(((raw >> 14) & 7) >= 5, (raw & ~np.uint32(7 << 14)) | np.uint32(4 << 14), raw).astype("<u4")
    out = decode_mine(raw, Calibration.from_modifiers(mods, 1.8 / 163840, 3300), spike=False).current_ua
    for k in range(0, 3000, 7):                      # the formula written out, with no filter state involved
        w = int(raw[k])
        r = str((w >> 14) & 7)
        adc = (w & 0x3FFF) * 4
        rwg = (adc - mods["O"][r]) * (1.8 / 163840 / mods["R"][r])
        v = mods["UG"][r] * (rwg * (mods["GS"][r] * rwg + mods["GI"][r]) + (mods["S"][r] * 3.3 + mods["I"][r])) * 1e6
        assert out[k] == pytest.approx(v, rel=2e-6, abs=2e-4)



# ------------------------------------------------------------------------------------------------ supply voltage
def test_samples_follow_the_supply_voltage_like_nordics_current_vdd():
    cal = Calibration.from_metadata_text(META, vdd_mv=3300)
    assert float(cal.S[0]) > 0                                          # the real unit has a supply-dependent term (S, 4e-8 .. 3.5e-3)
    raw = REAL[:4000]
    d = Ppk2Decoder(cal, spike_filter=True)
    first = d.decode(raw[:2000].tobytes()).current_ua
    cal.set_vdd(1800)                                                   # a programmed step happened between the two chunks
    second = d.decode(raw[2000:].tobytes()).current_ua
    ref = NordicReference(META, 3300)
    ref.start_measuring()
    a = ref.decode(raw[:2000])
    ref.set_vdd(1800)
    b = ref.decode(raw[2000:])
    assert np.allclose(first, a, atol=2e-4) and np.allclose(second, b, atol=2e-4)
    # ... and the step really matters: with a stale 3.3 V the second half would be off by exactly S * dV in the range-0 case
    stale = Ppk2Decoder(Calibration.from_metadata_text(META, vdd_mv=3300), spike_filter=True)
    stale.decode(raw[:2000].tobytes())
    old = stale.decode(raw[2000:].tobytes()).current_ua
    shift = float(np.mean(second - old))
    expected = float(cal.UG[0] * cal.S[0] * (1.8 - 3.3) * 1e6)
    assert shift == pytest.approx(expected, rel=1e-3, abs=1e-6) and abs(shift) > 1e-5


def test_transport_updates_the_decoders_voltage_when_the_supply_is_set():
    class Api:
        def __init__(self):
            self.v = []

        def set_source_voltage(self, mv):
            self.v.append(mv)
    tr = Ppk2Transport(Ppk2Params(port="X", mode="source"))
    tr.api = Api()
    tr.cal = Calibration.from_metadata_text(META, vdd_mv=3300)
    dec = Ppk2Decoder(tr.cal)
    tr.set_source_voltage(2500)
    assert tr.api.v == [2500] and tr.cal.vdd_mv == 2500.0 and dec.cal.vdd_mv == 2500.0
    sim = SimPpk2Transport(SimParams(), type("C", (), {"now": staticmethod(lambda: 0)})(), "s")
    sim.configure_supply(True, 3300, True)
    sim._open = True
    sim.set_source_voltage(1500)
    assert sim.cal.vdd_mv == 1500.0


def test_process_transport_updates_the_parent_side_decoder_after_the_child_acknowledged():
    from app.devices.proc_reader import Ppk2ProcessTransport
    sim = SimParams(seed=3).to_dict()
    sim["_supply"] = {"source_mode": True, "mv": 3300, "dut": True}
    tr = Ppk2ProcessTransport(Ppk2Params(port="SIM", mode="source"), sim=sim)
    tr.open()
    try:
        dec = tr.make_decoder()
        assert dec.cal.vdd_mv == 3300.0
        tr.set_source_voltage(1900)
        assert dec.cal.vdd_mv == 1900.0
    finally:
        tr.close()
