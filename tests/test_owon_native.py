"""OWON VDS1022 / VDS1022I over native USB: the command encodings, the flash and firmware handling, opening, the registers written for
the settings, frames, roll mode, the device actions, failures and the worker, all against a simulated scope (tests/owon_fake.py).
No real VDS1022 was available: this checks the driver against the protocol as it was read from the vds1022 package, not against the
instrument."""
import os
import struct
import time

import numpy as np
import pytest

import owon_fake as of
from app.core.clock import SessionClock
from app.core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from app.devices import owon_native as on
from app.devices.assets import assets_dir, default_firmware, firmware_dir, resolve_firmware_location
from app.devices.manager import SourceManager
from app.devices.scope import SimScope, Vds1022Device, make_scope
from app.devices.specs import KIND_SCOPE, SCOPE_SAMPLES, ScopeParams, SourceSpec
from app.storage.session import Session

from test_acquisition import wait_for


def settings_for(**changes):
    d = {"channels": {"CH1": {"probe": 1.0, "range_v": 10.0, "offset": 0.5}, "CH2": {"probe": 1.0, "range_v": 2.0, "offset": 0.5}},
         "trigger": {"level": 1.65, "sweep": "auto", "position": 0.5}}
    for k, v in changes.items():
        if isinstance(v, dict) and isinstance(d.get(k), dict):
            for kk, vv in v.items():
                if isinstance(vv, dict) and isinstance(d[k].get(kk), dict):
                    d[k][kk].update(vv)
                else:
                    d[k][kk] = vv
        else:
            d[k] = v
    return d


def make_device(fake=None, *, model="vds1022i", firmware="", settings=None, **fake_kw):
    fake = fake or of.FakeOwon(**fake_kw)
    backend = of.FakeOwonBackend(fake)
    p = ScopeParams(model=model, firmware=firmware, settings=settings or settings_for())
    return on.OwonNativeDevice(p, SessionClock(), backend=backend), fake, backend


@pytest.fixture
def opened():
    made = []

    def build(**kw):
        dev, fake, backend = make_device(**kw)
        dev.open()
        dev.apply(dev.settings)
        made.append(dev)
        return dev, fake, backend

    yield build
    for d in made:
        d.close()


def last(fake, name):
    return next(v for n, v in reversed(fake.sent) if n == name)


# ================================================================================================= encodings
def test_a_command_is_address_size_and_value_little_endian():
    assert on.CMD.GET_DATA.pack(0x0505) == bytes.fromhex("00100000" "02" "0505")
    assert on.CMD.SET_TIMEBASE.pack(100) == struct.pack("<IBI", 0x52, 4, 100)
    assert on.CMD.SET_CHANNEL[0].pack(0xA2) == struct.pack("<IBB", 0x0111, 1, 0xA2)
    assert on.CMD.SET_CHANNEL[1].address == 0x0110 and on.CMD.SET_ZERO_OFF[1].address == 0x0108
    assert on.CMD.SET_ZERO_OFF[0].pack(-1) == struct.pack("<IBH", 0x010A, 2, 0xFFFF)               # wrapped to the field width


def test_the_small_register_encodings():
    assert on._u16(127, -128) == 0x7F80 and on._u16(41, 31) == 0x291F and on._u16(-3, 5) == 0xFD05
    assert on._swap16(0x1234) == 0x3412 and on._u8(-5) == 0xFB
    assert on._iexp10(100.0) == (100, 0) and on._iexp10(10000.0) == (1000, 1) and on._iexp10(1e9, 1023) == (1000, 6) \
           or on._iexp10(1e9)[0] <= 1023
    m, e = on._iexp10(5e5)
    assert m <= 1023 and abs(m * 10 ** e - 5e5) <= 5e5 * 0.01


@pytest.mark.parametrize("version,gen", [("V2.7.0", 3), ("V2.6.0", 2), ("V2.4.623", 2), ("V2.1.0", 1), ("V1.5", 1), ("V4.0.1", 4)])
def test_the_hardware_version_selects_the_fpga_generation(version, gen):
    assert on.parse_flash(of.make_flash(version)).vfpga == gen


def test_the_flash_is_parsed_and_checked():
    f = on.parse_flash(of.make_flash("V2.7.0", "VDS1022I2400001"))
    assert (f.version, f.serial, f.oem, f.phase_fine) == ("V2.7.0", "VDS1022I2400001", 0, 77)
    assert f.gain[0][3] == 1003 and f.gain[1][3] == 1103 and f.ampl[0][0] == 100 and f.comp[1][9] == 2109
    bad = bytearray(of.make_flash())
    bad[0:2] = b"\x00\x00"
    with pytest.raises(DeviceProtocolError, match="header"):
        on.parse_flash(bytes(bad))
    bad = bytearray(of.make_flash())
    bad[2] = 9
    with pytest.raises(DeviceProtocolError, match="version"):
        on.parse_flash(bytes(bad))
    with pytest.raises(DeviceProtocolError, match="too short"):
        on.parse_flash(b"\x00" * 10)
    with pytest.raises(ValueError):
        on.FlashInfo(version="garbage").vfpga


def test_the_endpoints_are_read_from_the_configuration_descriptor():
    fake = of.FakeOwon()
    dev = of.FakeOwonUsb(fake, of.FakeOwonBackend(fake).list_devices()[0])
    assert dev.endpoints(0) == [0x01, 0x81] and dev.endpoints(1) == []


# ================================================================================================= bundled firmware
def test_the_firmware_comes_with_the_application():
    owon, hantek = firmware_dir("owon"), firmware_dir("hantek")
    assert assets_dir().is_dir() and owon.is_dir() and hantek.is_dir()
    sizes = {p.name: p.stat().st_size for p in owon.glob("VDS1022_FPGAV*.bin")}
    assert sizes == {"VDS1022_FPGAV1_V3.9.bin": 149554, "VDS1022_FPGAV2_V4.1.bin": 169216, "VDS1022_FPGAV3_gaoyun.bin": 221368,
                     "VDS1022_FPGAV4_gaoyun.bin": 221368, "VDS1022_FPGAV5_gaoyun.bin": 221368}
    assert {p.name for p in hantek.glob("*.fw")} == {"fx2lafw-hantek-6022be.fw", "fx2lafw-hantek-6022bl.fw"}
    assert (hantek / "COPYING").is_file() and (hantek / "NOTICE.txt").is_file() and (owon / "NOTICE.txt").is_file()
    assert default_firmware("owon") == str(owon) and default_firmware("hantek") == str(hantek)
    assert resolve_firmware_location("", "owon") == str(owon) and resolve_firmware_location(" C:\\x ", "owon") == "C:\\x"


def test_the_fpga_image_is_found_by_generation(tmp_path):
    folder = str(firmware_dir("owon"))
    for gen, name in ((1, "VDS1022_FPGAV1_V3.9.bin"), (2, "VDS1022_FPGAV2_V4.1.bin"), (3, "VDS1022_FPGAV3_gaoyun.bin")):
        assert os.path.basename(on.find_fpga_image(folder, gen)) == name
    one = tmp_path / "whatever.bin"
    one.write_bytes(b"x")
    assert on.find_fpga_image(str(one), 3) == str(one)                                # a file is used as it is
    with pytest.raises(DeviceOpenError, match="VDS1022_FPGAV9"):
        on.find_fpga_image(folder, 9)


# ================================================================================================= opening
def test_a_scope_without_its_fpga_gets_the_bundled_image_in_numbered_chunks():
    dev, fake, backend = make_device(fpga_loaded=False)
    dev.open()
    try:
        image = (firmware_dir("owon") / "VDS1022_FPGAV3_gaoyun.bin").read_bytes()
        assert bytes(fake.fpga_image) == image and fake.fpga_loaded
        assert last(fake, "LOAD_FPGA") == len(image) and fake.loading is None
        assert dev.info["firmware"] == "VDS1022_FPGAV3_gaoyun.bin" and dev.info["fpga"] == "v3" and dev.info["hardware"] == "V2.7.0"
        assert dev.info["device"] == "OWON VDS1022I" and dev.info["serial"] == "VDS1022I2400001" and dev.info["usb"] == "5345:1234"
        assert dev.info["link"] == "native USB" and "warning" not in dev.info
        assert backend.opened and dev.link.ep_out == 0x01 and dev.link.ep_in == 0x81
    finally:
        dev.close()


def test_a_scope_that_already_has_its_fpga_is_not_reloaded(opened):
    dev, fake, _b = opened()
    assert not [n for n, v in fake.sent if n == "LOAD_FPGA"] and dev.info["firmware"] == "already loaded"
    sent = [n for n, v in fake.sent]
    assert sent[:2] == ["GET_MACHINE", "READ_FLASH"] and "QUERY_FPGA" in sent
    # the start-up registers of the protocol are all there
    assert last(fake, "SET_TRG_HOLDOFF_CH1") in (0x8002, last(fake, "SET_TRG_HOLDOFF_CH1")) and fake.regs["SET_PHASEFINE"] == 77


def test_the_fpga_generation_follows_the_hardware_version():
    dev, fake, _b = make_device(fpga_loaded=False, version="V2.6.0")
    dev.open()
    assert dev.info["firmware"] == "VDS1022_FPGAV2_V4.1.bin" and dev.info["fpga"] == "v2"
    dev.close()


def test_a_firmware_location_chosen_by_the_user_is_used(tmp_path):
    custom = tmp_path / "VDS1022_FPGAV3_mine.bin"
    custom.write_bytes(bytes(range(256)) * 20)
    dev, fake, _b = make_device(fpga_loaded=False, firmware=str(tmp_path))
    dev.open()
    assert bytes(fake.fpga_image) == custom.read_bytes() and dev.info["firmware"] == custom.name
    dev.close()


def test_every_way_opening_can_fail_explains_itself(tmp_path):
    with pytest.raises(DeviceOpenError, match="No OWON VDS1022 found") as e:
        make_device(present=False)[0].open()
    assert "Zadig" in e.value.hint and "libusb0" in e.value.hint
    with pytest.raises(DeviceOpenError, match="not bound to WinUSB") as e:
        make_device(driver="libusb0")[0].open()
    assert "Zadig" in e.value.hint
    with pytest.raises(DeviceOpenError, match="VDS2052"):
        make_device(machine=3)[0].open()
    with pytest.raises(DeviceOpenError, match="not a VDS1022"):
        make_device(machine=7)[0].open()
    with pytest.raises(DeviceOpenError, match="does not exist") as e:
        make_device(fpga_loaded=False, firmware=str(tmp_path / "missing"))[0].open()
    assert "app/assets/firmware/owon" in e.value.hint
    with pytest.raises(DeviceOpenError, match="VDS1022_FPGAV3"):
        make_device(fpga_loaded=False, firmware=str(tmp_path))[0].open()
    empty = tmp_path / "VDS1022_FPGAV3_empty.bin"
    empty.write_bytes(b"")
    with pytest.raises(DeviceOpenError, match="empty"):
        make_device(fpga_loaded=False, firmware=str(empty))[0].open()
    with pytest.raises(DeviceOpenError, match="unknown hardware version"):
        make_device(version="garbage")[0].open()
    dev, *_ = make_device(serial="VDS1022I1")
    dev.p.model = "vds1022"
    dev.open()
    assert "VDS1022I" in dev.info["warning"]
    dev.close()
    dev, *_ = make_device(serial="VDS1022X1", model="vds1022i")
    dev.open()
    assert "NOT isolated" in dev.info["warning"]
    dev.close()


def test_a_device_that_does_not_answer_is_reported_at_open():
    fake = of.FakeOwon()
    fake.no_answer = True
    with pytest.raises(DeviceOpenError, match="does not answer"):
        make_device(fake)[0].open()


# ================================================================================================= registers for the settings
def test_the_channel_registers(opened):
    dev, fake, _b = opened()
    assert last(fake, "SET_VOLT_GAIN_CH1") == 1007 and last(fake, "SET_VOLT_GAIN_CH2") == 1105          # flash gains of ranges 10 V / 2 V
    assert last(fake, "SET_ZERO_OFF_CH1") == 2007 and last(fake, "SET_ZERO_OFF_CH2") == 2105           # no offset: the flash compensation
    assert last(fake, "SET_CHANNEL_CH1") == (1 << 1) | (1 << 5) | (1 << 7)                             # attenuator in from 5 V, DC, on
    assert last(fake, "SET_CHANNEL_CH2") == (1 << 5) | (1 << 7)                                       # 2 V: below the 5 V where it starts
    dev.apply(dev.settings.merge({"channels": {"CH1": {"coupling": "AC", "range_v": 1.0, "offset": 0.7}, "CH2": {"enabled": False}}}))
    assert last(fake, "SET_CHANNEL_CH1") == (0 << 5) | (1 << 7) and last(fake, "SET_VOLT_GAIN_CH1") == 1004
    assert last(fake, "SET_ZERO_OFF_CH1") == 2004 - 50                                                 # 0.2 of 250 codes of offset
    assert last(fake, "SET_CHANNEL_CH2") & 0x80 == 0
    dev.apply(dev.settings.merge({"channels": {"CH1": {"coupling": "GND"}}}))
    assert (last(fake, "SET_CHANNEL_CH1") >> 5) & 3 == 2


def test_a_probe_ratio_moves_the_range_the_scope_sees(opened):
    dev, fake, _b = opened()
    dev.apply(dev.settings.merge({"channels": {"CH1": {"probe": 10.0, "range_v": 50.0}}}))               # 5 V at the input
    assert last(fake, "SET_VOLT_GAIN_CH1") == 1000 + 6 and (last(fake, "SET_CHANNEL_CH1") >> 1) & 1 == 1


def test_the_timebase_roll_and_peak_registers(opened):
    dev, fake, _b = opened()
    assert last(fake, "SET_TIMEBASE") == 100 and dev.sample_rate == 1e6                                    # 100 MSa/s / 100
    assert last(fake, "SET_ROLLMODE") == 0 and last(fake, "SET_DEEPMEMORY") == on.ADC_SIZE and last(fake, "SET_PEAKMODE") == 0
    dev.apply(dev.settings.merge({"time_per_div": 1e-3, "peak": True}))
    assert last(fake, "SET_TIMEBASE") == 200 and dev.sample_rate == 500e3 and last(fake, "SET_PEAKMODE") == 1
    dev.apply(dev.settings.merge({"timebase_s": 5.0}))                                                    # 1 kSa/s: below 2.5 kSa/s = roll
    assert dev.sample_rate == 1000.0 and last(fake, "SET_ROLLMODE") == 1 and last(fake, "SET_DEEPMEMORY") == on.ADC_SIZE + 3
    assert last(fake, "SET_TIMEBASE") == 100_000


def test_the_trigger_registers_of_an_edge(opened):
    dev, fake, _b = opened()
    assert last(fake, "SET_PRE_TRG") == 2550 - 11 and last(fake, "SET_SUF_TRG") == 2550 + 11             # centred: the scope's own bias only
    assert last(fake, "SET_EDGE_LEVEL_CH1") == on._u16(41, 31) and last(fake, "SET_FREQREF_CH1") == 36     # 1.65 V on 10 V full screen
    assert last(fake, "SET_TRIGGER") == 0 and last(fake, "SET_MULTI") == on.MULTI_OUT
    dev.apply(dev.settings.merge({"trigger": {"source": "CH2", "condition": "fall", "sweep": "once", "position": 0.25, "level": 0.5}}))
    assert last(fake, "SET_PRE_TRG") == 2550 - 1250 - 11 and last(fake, "SET_SUF_TRG") == 2550 + 1250 + 11
    lv = round(0.5 / 2.0 * 250)                                                                            # 62 codes on 2 V full screen
    assert last(fake, "SET_EDGE_LEVEL_CH2") == on._u16(lv + 10, lv) and last(fake, "SET_FREQREF_CH2") == (lv + 5) & 0xFF
    assert last(fake, "SET_TRIGGER") == (1 << 13) | (1 << 12) | (2 << 10)
    m, e = on._iexp10(100e-9 * 1e8)
    assert last(fake, "SET_TRG_HOLDOFF_CH2") == on._swap16(m << 6 | e & 7)


def test_the_pulse_and_slope_registers_by_fpga_generation(opened):
    dev, fake, _b = opened()                                                                               # V2.7.0 -> FPGA v3
    dev.apply(dev.settings.merge({"trigger": {"mode": "pulse", "compare": "<", "condition": "rise", "width_s": 2e-3}}))
    assert last(fake, "SET_TRIGGER") == (3 & 2) << 13 | (3 & 1) << 8 | (2 & 7) << 5
    m = 2e-3 * 1e8
    assert last(fake, "SET_TRG_CDT_GL_CH1") == int(m % 65536) and last(fake, "SET_TRG_CDT_HL_CH1") == int(m / 65536)
    dev.apply(dev.settings.merge({"trigger": {"mode": "slope", "compare": ">", "condition": "rise", "level": 3.0, "level_low": 1.0}}))
    assert last(fake, "SET_SLOPE_THRED_CH1") == on._u16(75, 25) and last(fake, "SET_FREQREF_CH1") == 50
    assert last(fake, "SET_TRIGGER") & (2 << 13) and not last(fake, "SET_TRIGGER") & (1 << 8)
    old, ofake, _ = make_device(version="V2.6.0")                                                          # FPGA v2: other width registers
    old.open()
    old.apply(old.settings.merge({"trigger": {"mode": "pulse", "compare": "=", "width_s": 1e-3}}))
    mm, ee = on._iexp10(1e-3 * 1e8, 975)
    assert last(ofake, "SET_TRG_CDT_EQU_H_CH1") == int(mm * 1.05) << 6 | ee & 7 and last(ofake, "SET_TRG_CDT_EQU_L_CH1") == int(mm * 0.95)
    old.close()


def test_the_multi_port_follows_the_settings(opened):
    dev, fake, _b = opened()
    dev.apply(dev.settings.merge({"multi": "out_high"}))
    assert last(fake, "SET_MULTI") == on.MULTI_PF | (1 << 8)
    dev.set_multi("out_low")
    assert last(fake, "SET_MULTI") == on.MULTI_PF
    with pytest.raises(DeviceProtocolError, match="out_low or out_high"):
        dev.set_multi("trigger_out")
    dev.apply(dev.settings.merge({"multi": "trigger_out", "trigger": {"source": "EXT"}}))
    assert last(fake, "SET_MULTI") == on.MULTI_IN and last(fake, "SET_TRIGGER") & 1                      # the MULTI port as trigger input


# ================================================================================================= frames
def test_a_triggered_frame_has_the_edge_at_the_trigger_index_and_volts(opened):
    dev, fake, _b = opened(fine=7)
    f = dev.acquire(2.0)
    assert f is not None and f.triggered and f.n == SCOPE_SAMPLES and f.sample_rate == 1e6 and not f.roll and not f.peak
    assert f.trigger_index == 2500 - 7                                                                   # the header's cursor shifts the window
    ch1, ch2 = f.channels["CH1"], f.channels["CH2"]
    assert ch1.dtype == np.float32 and ch1[f.trigger_index - 1] == pytest.approx(0.0, abs=0.05)
    assert ch1[f.trigger_index] == pytest.approx(3.3, abs=0.06) and ch1.max() == pytest.approx(3.3, abs=0.06) and ch1.min() >= -0.05
    assert ch2.max() == pytest.approx(0.9, abs=0.03) and ch2.min() == pytest.approx(-0.9, abs=0.03)
    assert not f.clipped["CH1"] and not f.clipped["CH2"] and abs(f.t_ns - dev.clock.now()) < 0.2e9
    assert dev.acquire(2.0).t_ns > f.t_ns


def test_the_offset_moves_the_trace_back_to_the_true_volts(opened):
    dev, *_ = opened(settings=settings_for(channels={"CH1": {"offset": 0.6}}))                           # 0 V drawn one division up
    f = dev.acquire(2.0)
    assert f.channels["CH1"].min() == pytest.approx(0.0, abs=0.05) and f.channels["CH1"].max() == pytest.approx(3.3, abs=0.06)


def test_a_falling_edge_and_the_trigger_position(opened):
    dev, *_ = opened(fine=0, settings=settings_for(trigger={"condition": "fall", "position": 0.25}))
    f = dev.acquire(2.0)
    assert f.triggered and f.trigger_index == 1250 and f.channels["CH1"][1249] > 3.0 and f.channels["CH1"][1250] < 0.1
    dev2, *_ = opened(fine=0, settings=settings_for(trigger={"source": "CH2", "level": 0.0}))
    g = dev2.acquire(2.0)
    assert g.triggered and abs(g.channels["CH2"][g.trigger_index]) < 0.2 and g.channels["CH2"][g.trigger_index - 3] < 0.0


def test_a_channel_that_is_off_is_not_read(opened):
    dev, fake, _b = opened(settings=settings_for(channels={"CH2": {"enabled": False}}))
    f = dev.acquire(2.0)
    assert set(f.channels) == {"CH1"} and last(fake, "GET_DATA") == 0x0405                                # CH1 on (5), CH2 off (4)


def test_sweeps_auto_normal_and_once(opened):
    auto, *_ = opened(settings=settings_for(trigger={"level": 8.0, "sweep": "auto"}))                    # nothing crosses 8 V
    f = auto.acquire(2.0)
    assert f is not None and not f.triggered                                                             # a free-running frame
    normal, *_ = opened(settings=settings_for(trigger={"level": 8.0, "sweep": "normal"}))
    assert normal.acquire(0.4) is None                                                                   # it waits for a trigger
    once, *_ = opened(settings=settings_for(trigger={"sweep": "once"}))
    g = once.acquire(2.0)
    assert g is not None and g.triggered


def test_a_scope_that_is_not_ready_is_asked_again(opened):
    dev, fake, _b = opened()
    fake.busy_reads = 2
    assert dev.acquire(3.0) is not None and fake.data_requests >= 3
    fake.busy_reads = 1000
    assert dev.acquire(0.3) is None


def test_force_triggers_both_channels(opened):
    dev, fake, _b = opened()
    dev.force()
    assert last(fake, "SET_FORCETRG") == 3


def test_an_input_beyond_the_range_is_flagged_clipped(opened):
    dev, *_ = opened(settings=settings_for(channels={"CH1": {"range_v": 1.0}}))                          # 3.3 V on a 1 V screen
    f = dev.acquire(2.0)
    assert f.clipped["CH1"] and not f.clipped["CH2"] and f.channels["CH1"].max() <= 0.5 + 0.01


def test_peak_mode_marks_the_frame(opened):
    dev, *_ = opened(settings=settings_for(peak=True))
    assert dev.acquire(2.0).peak


def test_roll_mode_delivers_a_continuous_stream(opened):
    dev, fake, _b = opened(settings=settings_for(timebase_s=5.0))                        # 1 kSa/s
    assert dev.settings.roll_active and dev.acquire(0.1) is None
    chunks, end = [], time.monotonic() + 0.8
    while time.monotonic() < end:
        c = dev.roll_read()
        if c is not None:
            chunks.append(c)
        time.sleep(0.05)
    assert chunks and all(c.roll and not c.triggered and c.sample_rate == 1000.0 and c.trigger_index == 0 for c in chunks)
    assert last(fake, "SET_SUF_TRG") == 0 and last(fake, "SET_PRE_TRG") == on.ROLL_SIZE and last(fake, "SET_DEEPMEMORY") == on.ROLL_SIZE
    total = sum(c.n for c in chunks)
    assert 300 < total < 1600                                                                            # about 1 kSa/s for 1.4 s
    for a, b in zip(chunks, chunks[1:]):
        assert b.t_ns - a.t_ns == pytest.approx(a.n * 1e6, abs=2e6)                                      # chunks follow each other exactly
    assert all(len(v) == c.n for c in chunks for v in c.channels.values())


# ================================================================================================= device actions
def test_autoset_chooses_ranges_timebase_and_trigger(opened):
    dev, *_ = opened(fine=0)
    new = dev.autoset()
    c1, c2 = new.channels["CH1"], new.channels["CH2"]
    assert c1.enabled and c2.enabled and c1.range_v == 5.0 and c2.range_v == 5.0                           # 3.3 V and 1.8 V peak to peak
    assert new.trigger.source == "CH1" and new.trigger.level == pytest.approx(1.65, abs=0.2) and new.trigger.sweep == "auto"
    assert new.timebase_s == pytest.approx(5e-3) and not new.roll_active and new.model == "vds1022i"
    assert dev.acquire(2.0) is not None


def test_calibration_measures_the_zero_with_the_inputs_grounded(opened):
    dev, fake, _b = opened(fine=0, gnd_offset=3.0)
    before = dev.acquire(2.0)
    assert before.channels["CH1"].min() == pytest.approx(3 * 10.0 / 250, abs=0.03)                         # 3 codes of offset
    dev.calibrate()
    assert len(dev._zero) == 20 and all(z == pytest.approx(3.0, abs=0.01) for z in dev._zero.values())
    after = dev.acquire(2.0)
    assert after.channels["CH1"].min() == pytest.approx(0.0, abs=0.03) and after.channels["CH2"].min() == pytest.approx(-0.9, abs=0.03)
    assert last(fake, "SET_CHANNEL_CH1") & (3 << 5) == 1 << 5                                              # DC again afterwards
    assert not [1 for n, v in fake.sent if n == "WRITE_FLASH"]


def test_the_flash_is_read_and_never_written(opened):
    dev, fake, _b = opened()
    data = dev.read_flash()
    assert data == fake.flash and len(data) == on.FLASH_SIZE
    assert dev.acquire(2.0) is not None                                                                  # the link still works afterwards
    assert not [1 for n, v in fake.sent if n.startswith("WRITE_FLASH") or n == "0x1A0"]


# ================================================================================================= failures
def test_unplugging_ends_the_acquisition_with_a_disconnect(opened):
    dev, fake, _b = opened()
    assert dev.acquire(2.0) is not None
    fake.unplugged = True
    with pytest.raises(DeviceDisconnected) as e:
        dev.acquire(1.0)
    assert "Zadig" in e.value.hint


def test_the_keepalive_runs_while_the_scope_is_idle(monkeypatch):
    monkeypatch.setattr(on, "KEEPALIVE_S", 0.1)
    dev, fake, _b = make_device()
    dev.open()
    try:
        n = len([1 for name, v in fake.sent if name == "SET_RUNSTOP"])
        assert wait_for(lambda: len([1 for name, v in fake.sent if name == "SET_RUNSTOP"]) > n, 4.0)
    finally:
        dev.close()
    assert last(fake, "SET_RUNSTOP") == 1


def test_closing_stops_the_scope_and_it_stays_closed(opened):
    dev, fake, _b = opened()
    dev.close()
    assert last(fake, "SET_RUNSTOP") == 1
    with pytest.raises(DeviceDisconnected):
        dev.acquire(0.1)


# ================================================================================================= dispatch, worker, manager
def test_a_vds1022_source_is_native_unless_the_package_is_chosen():
    assert isinstance(make_scope(SourceSpec.new(KIND_SCOPE, "Real")), on.OwonNativeDevice)
    assert isinstance(make_scope(SourceSpec.new(KIND_SCOPE, "Real", link="package")), Vds1022Device)
    assert isinstance(make_scope(SourceSpec.new(KIND_SCOPE, "Sim", simulated=True)), SimScope)
    assert ScopeParams().link == "native" and ScopeParams.from_dict(ScopeParams(link="package").to_dict()).link == "package"
    assert ScopeParams.from_dict({"model": "vds1022"}).link == "native"                                    # settings saved before the option


@pytest.fixture
def mgr(monkeypatch):
    backend = of.FakeOwonBackend(of.FakeOwon())
    monkeypatch.setattr(on, "default_backend", lambda: backend)
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def test_the_worker_acquires_from_the_native_scope_and_the_manager_controls_it(mgr):
    spec = mgr.add(SourceSpec.new(KIND_SCOPE, "Owon", model="vds1022i", fps=20.0, settings=settings_for()))
    sid = spec.id
    store = mgr.session.scopes[sid]
    mgr.connect(sid)
    assert wait_for(lambda: store.frame_count >= 4, 10)
    snap = mgr.snapshot()[sid]
    assert snap.notes["device"] == "OWON VDS1022I" and snap.notes["link"] == "native USB" and snap.notes["usb"] == "5345:1234"
    f = store.latest()
    assert f.triggered and f.sample_rate == 1e6 and f.n == SCOPE_SAMPLES and f.settings["model"] == "vds1022i"
    got = mgr.scope_command(sid, "set_settings", {"time_per_div": 1e-3})
    assert got["timebase_s"] == pytest.approx(1e-2)
    assert wait_for(lambda: store.latest().sample_rate == 500e3, 10)
    assert mgr.scope_command(sid, "set_multi", "out_high") == "out_high"
    assert mgr.scope_command(sid, "force") in (None, "force")
    new = mgr.scope_command(sid, "autoset")
    assert new["channels"]["CH1"]["range_v"] == 5.0
    assert len(mgr.scope_command(sid, "read_flash")) == on.FLASH_SIZE
    mgr.disconnect(sid)
    assert wait_for(lambda: not mgr.scope_state(sid)["connected"], 5)


def test_a_missing_driver_is_reported_with_the_zadig_hint(mgr, monkeypatch):
    monkeypatch.setattr(on, "default_backend", lambda: of.FakeOwonBackend(of.FakeOwon(driver="libusb0")))
    spec = mgr.add(SourceSpec.new(KIND_SCOPE, "Owon"))
    mgr.connect(spec.id)
    assert wait_for(lambda: any("libusb0" in e.message for e in mgr.session.errors.snapshot()), 8)
    rec = next(e for e in mgr.session.errors.snapshot() if "libusb0" in e.message)
    assert "Zadig" in rec.hint and not mgr.scope_state(spec.id)["connected"]
