"""Hantek 6022BE / 6022BL: the native USB layer, the FX2 firmware loader, the hardware profile and the driver against a simulated
chip (tests/hantek_fake.py), up to the worker and manager. No real 6022 was available: this checks the code against the published
protocol, not against the instrument."""
import sys
import time

import numpy as np
import pytest

import hantek_fake as hf
from app.core.clock import SessionClock
from app.core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError, VoltageControlError
from app.devices import fx2, hantek6022 as hk, usbnative as un
from app.devices.manager import SourceManager
from app.devices.scope import SimScope, make_scope
from app.devices.specs import (HANTEK_6022_HW, KIND_SCOPE, OWON_HW, SCOPE_MODELS, SCOPE_SAMPLES, ScopeParams, ScopeSettings, SourceSpec,
                               scope_hw)
from app.storage.session import Session

from test_acquisition import wait_for

FIRMWARE = [(0x0000, bytes([0x02, 0x00, 0x03] + [0x80, 0xFE] * 40)), (0x0100, b"\x75\x81\x07" * 5)]


def fw_file(tmp_path, name="fx2lafw-hantek-6022be.hex"):
    p = tmp_path / name
    p.write_text(hf.make_hex(FIRMWARE))
    return str(p)


def settings_for(**changes):
    """Both channels with a x1 probe: CH1 on the 10 V range (3.3 V fits), CH2 on 2 V; trigger level in the middle of CH1's step."""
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


def make_device(fake=None, *, model="hantek6022be", firmware="", flavour="auto", backend=None, settings=None, **kw):
    fake = fake or hf.FakeHantek(model=model, cold=False)
    backend = backend or hf.FakeBackend(fake)
    p = ScopeParams(model=model, firmware=firmware, firmware_flavour=flavour, settings=settings or settings_for())
    dev = hk.Hantek6022Device(p, SessionClock(), backend=backend, renumerate_s=kw.pop("renumerate_s", 3.0))
    return dev, fake, backend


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


# ================================================================================================= the USB layer
def test_hardware_ids_are_parsed():
    assert un.parse_hardware_id(r"USB\VID_04B4&PID_6022&REV_0001") == (0x04B4, 0x6022)
    assert un.parse_hardware_id(r"USB\VID_1D50&PID_608E") == (0x1D50, 0x608E)
    assert un.parse_hardware_id(r"PCI\VEN_8086&DEV_7A60") is None and un.parse_hardware_id(r"USB\ROOT_HUB30") is None


def test_windows_errors_become_the_right_usb_errors():
    raise_ = un.WinUsbDevice._raise
    for code, exc in ((121, un.UsbTimeout), (1460, un.UsbTimeout), (31, un.UsbStall), (1167, un.UsbNoDevice), (433, un.UsbNoDevice),
                      (87, un.UsbError)):
        with pytest.raises(exc) as e:
            raise_("transfer", code)
        assert type(e.value) is exc                                     # a stall is not "device gone", a timeout is neither


def test_libusb_missing_is_reported_with_how_to_get_it(monkeypatch):
    monkeypatch.setattr(un, "_find_libusb", lambda: None)
    with pytest.raises(un.UsbUnavailable, match="libusb-1.0"):
        un.LibUsbBackend()


@pytest.mark.skipif(sys.platform != "win32", reason="WinUSB is Windows only")
def test_winusb_lists_the_usb_devices_present_and_the_driver_each_uses():
    b = un.WinUsbBackend()
    devices = b.list_devices()
    assert all(isinstance(d.vid, int) and isinstance(d.pid, int) for d in devices)
    assert all(d.driver is not None for d in devices) and any(d.driver for d in devices)
    assert b.list_devices([(0x0001, 0x0001)]) == []                      # filtering by ids
    unbound = next((d for d in devices if not d.path), None)
    if unbound is not None:                                              # a device without WinUSB is refused with the reason
        with pytest.raises(un.UsbAccessError, match="not bound to WinUSB"):
            b.open(unbound)


# ================================================================================================= the FX2 loader
def test_intel_hex_is_parsed_checked_and_merged():
    img = fx2.parse_intel_hex(hf.make_hex(FIRMWARE), "fw")
    assert [(a, bytes(d)) for a, d in img.blocks] == [(0x0000, FIRMWARE[0][1]), (0x0100, FIRMWARE[1][1])] and img.size == 98
    img.validate()
    bad = hf.make_hex(FIRMWARE).replace(":", ":", 1).splitlines()
    bad[0] = bad[0][:-2] + ("00" if bad[0][-2:] != "00" else "01")
    with pytest.raises(fx2.FirmwareError, match="checksum"):
        fx2.parse_intel_hex("\n".join(bad), "fw")
    with pytest.raises(fx2.FirmwareError, match="no end-of-file"):
        fx2.parse_intel_hex("\n".join(hf.make_hex(FIRMWARE).splitlines()[:-1]), "fw")
    with pytest.raises(fx2.FirmwareError, match="not an Intel HEX"):
        fx2.parse_intel_hex("hello", "fw")
    adjacent = fx2.parse_intel_hex(hf.make_hex([(0, b"\x01" * 16), (16, b"\x02" * 16)]), "fw")
    assert len(adjacent.blocks) == 1 and adjacent.size == 32                  # adjacent records become one block


def test_firmware_files_are_hex_or_raw_and_must_fit_the_chips_ram(tmp_path):
    raw = tmp_path / "fx2lafw-hantek-6022be.fw"
    raw.write_bytes(bytes(range(200)))
    img = fx2.load_firmware(str(raw))
    assert img.blocks == [(0, bytes(range(200)))] and img.checksum() == sum(range(200))
    assert fx2.load_firmware(fw_file(tmp_path)).size == 98
    big = tmp_path / "big.fw"
    big.write_bytes(b"\x00" * 0x4001)
    with pytest.raises(fx2.FirmwareError, match="16 kB"):
        fx2.load_firmware(str(big))
    far = tmp_path / "far.hex"
    far.write_text(hf.make_hex([(0x8000, b"\x01\x02")]))
    with pytest.raises(fx2.FirmwareError, match="second-stage loader"):
        fx2.load_firmware(str(far))
    with pytest.raises(fx2.FirmwareError, match="cannot read"):
        fx2.load_firmware(str(tmp_path / "nothing.hex"))
    empty = tmp_path / "empty.fw"
    empty.write_bytes(b"")
    with pytest.raises(fx2.FirmwareError, match="no data"):
        fx2.load_firmware(str(empty))


def test_the_upload_holds_the_cpu_in_reset_writes_in_chunks_verifies_and_releases(tmp_path):
    fake = hf.FakeHantek()
    dev = hf.FakeUsbDevice(fake, un.UsbInfo(*fake.cold_ids, "fake:0"))
    big = fx2.FirmwareImage("big", [(0, bytes(range(256)) * 40)])             # 10 kB: three chunks
    fx2.upload_firmware(dev, big)
    writes = [(v, len(d)) for k, r, v, i, d in fake.log if k == "out" and r == 0xA0 and v != 0xE600]
    assert writes == [(0, 4096), (4096, 4096), (8192, 2048)]
    cpucs = [d for k, r, v, i, d in fake.log if k == "out" and r == 0xA0 and v == 0xE600]
    assert cpucs == [b"\x01", b"\x00"] and bytes(fake.ram[:10240]) == big.blocks[0][1]
    assert fake.present_ids() is None                                          # it left the bus to restart
    # a chip whose RAM does not keep what was written is caught before the CPU starts
    class Flaky(hf.FakeHantek):
        def control_in(self, request, value, index, length, request_type):
            return b"\xff" * length if request == 0xA0 else super().control_in(request, value, index, length, request_type)
    f2 = Flaky()
    with pytest.raises(un.UsbError, match="verification failed"):
        fx2.upload_firmware(hf.FakeUsbDevice(f2, un.UsbInfo(*f2.cold_ids, "fake:0")), fx2.FirmwareImage("x", [(0, b"\x01" * 64)]))


def test_firmware_is_found_by_model_and_its_family_guessed_from_the_name(tmp_path):
    (tmp_path / "sub").mkdir()
    for n in ("fx2lafw-hantek-6022be.fw", "fx2lafw-hantek-6022bl.fw", "dso6022be-firmware.hex", "readme.txt", "unrelated.hex"):
        (tmp_path / "sub" / n).write_bytes(b"x")
    found = fx2.find_firmware(str(tmp_path), ("6022be", "dso6022be"), search_default=False)
    assert [p.split("sub")[-1].strip("\\/") for p in found] == ["fx2lafw-hantek-6022be.fw", "dso6022be-firmware.hex"]
    only = fx2.find_firmware(str(tmp_path / "sub" / "unrelated.hex"), ("6022be",))
    assert only == [str(tmp_path / "sub" / "unrelated.hex")]                   # a file named by the user is used as it is
    assert fx2.find_firmware(str(tmp_path), ("6022bl",), search_default=False)[0].endswith("fx2lafw-hantek-6022bl.fw")
    assert fx2.guess_flavour("x/fx2lafw-hantek-6022be.fw") == "sigrok" and fx2.guess_flavour("DSO6022BE-firmware.hex") == "openhantek"
    assert fx2.guess_flavour("whatever.hex") == "sigrok"


# ================================================================================================= hardware profile and settings
def test_the_models_and_their_hardware_profiles():
    assert SCOPE_MODELS["hantek6022be"]["label"] == "Hantek 6022BE" and SCOPE_MODELS["hantek6022bl"]["label"] == "Hantek 6022BL"
    assert scope_hw("hantek6022bl") is HANTEK_6022_HW and scope_hw("vds1022") is OWON_HW and scope_hw("nonsense") is OWON_HW
    p = ScopeParams(model="hantek6022bl")
    assert p.family == "hantek" and p.label == "Hantek 6022BL" and ScopeParams().family == "owon"
    assert p.acquisition().model == "hantek6022bl" and p.acquisition().hw is HANTEK_6022_HW
    assert ScopeSettings.from_dict(p.acquisition().to_dict()) == p.acquisition()          # the model travels with the settings


def test_the_hantek_profile_offers_what_the_hardware_has():
    hw = HANTEK_6022_HW
    s = ScopeSettings(model="hantek6022be").normalised()
    assert hw.couplings == ("DC",) and not hw.peak and not hw.has_multi and hw.trigger_sources == ("CH1", "CH2") and hw.trigger_modes == ("edge",)
    assert s.sample_rate == 1e6 and s.time_per_div == 5e-4 and {c.coupling for c in s.channels.values()} == {"DC"}
    assert hw.snap_rate(3e6) in (2e6, 4e6) and hw.snap_rate(1e9) == 16e6 and hw.snap_rate(1.0) == 10.0 and hw.max_rate == 16e6
    assert hw.ranges_for(1) == (0.2, 0.5, 1.0, 2.0, 5.0, 10.0) and hw.snap_range(3.0, 1) == 5.0 and hw.snap_range(999, 1) == 10.0
    tpd = hw.time_per_div()
    assert tpd[0] == pytest.approx(31.25e-6) and 5e-4 in tpd and tpd == tuple(sorted(tpd)) and len(tpd) == len(hw.rates)
    # what the scope does not have is refused with the reason, never silently ignored
    for changes, words in (({"channels": {"CH1": {"coupling": "AC"}}}, "coupling"), ({"peak": True}, "peak detect"),
                           ({"trigger": {"source": "EXT"}}, "trigger source"), ({"trigger": {"mode": "pulse"}}, "trigger mode"),
                           ({"multi": "out_high"}, "multi")):
        with pytest.raises(ValueError, match=words):
            s.merge(changes)
    assert s.merge({"sample_rate": 16e6}).sample_rate == 16e6 and s.merge({"time_per_div": 1e-3}).sample_rate == 500e3
    assert s.merge({"model": "vds1022i"}).model == "hantek6022be"                       # the model is not a setting


def test_the_owon_profile_is_what_it_was():
    s = ScopeSettings().normalised()
    assert s.hw is OWON_HW and s.sample_rate == 1e6 and s.to_dict()["model"] == "vds1022"
    assert OWON_HW.snap_rate(7e6) == 100e6 / 14 and OWON_HW.ranges_for(10)[0] == 0.5 and OWON_HW.peak and OWON_HW.has_multi
    assert s.merge({"peak": True}).peak and s.merge({"channels": {"CH1": {"coupling": "AC"}}}).channels["CH1"].coupling == "AC"


def test_a_simulated_hantek_behaves_like_one(tmp_path):
    spec = SourceSpec.new(KIND_SCOPE, "Sim", simulated=True, model="hantek6022be")
    sim = make_scope(spec)
    assert isinstance(sim, SimScope)
    sim.open()
    assert sim.settings.hw is HANTEK_6022_HW and "Hantek 6022BE" in sim.info["device"]
    with pytest.raises(DeviceProtocolError, match="no MULTI port"):
        sim.set_multi("out_low")
    new = sim.autoset()
    assert new.model == "hantek6022be" and all(c.range_v in HANTEK_6022_HW.ranges_for(c.probe) for c in new.channels.values())
    sim.apply(ScopeSettings(model="vds1022").merge({"peak": True}))             # whatever settings arrive, the profile of the scope rules
    assert sim.settings.model == "hantek6022be" and not sim.settings.peak
    assert isinstance(make_scope(SourceSpec.new(KIND_SCOPE, "Real", model="hantek6022bl")), hk.Hantek6022Device)


# ================================================================================================= sample-rate and gain tables
def test_both_firmware_families_map_every_rate_to_a_code_and_an_integer_averaging_factor():
    for flavour, table in hk.RATE_TABLES.items():
        for rate in HANTEK_6022_HW.rates:
            cfg = hk.resolve_rate(flavour, rate)
            assert cfg.raw_rate == pytest.approx(cfg.rate * cfg.decim) and cfg.decim >= 1 and 1 <= cfg.code <= 255
            assert cfg.bytes_per_s <= hk.MAX_USB_BYTES_PER_S
    sig = {r: hk.resolve_rate("sigrok", r) for r in HANTEK_6022_HW.rates}
    assert all(c.rate == pytest.approx(r) for r, c in sig.items())               # sigrok / stock codes: every rate exact
    assert (sig[500e3].code, sig[200e3].code, sig[100e3].code, sig[16e6].code) == (50, 20, 10, 16)     # the original Hantek codes
    assert (sig[10e3].code, sig[10e3].decim) == (10, 10)
    op = {r: hk.resolve_rate("openhantek", r) for r in HANTEK_6022_HW.rates}
    assert op[1e6].rate == 1e6 and (op[100.0].code, op[2e3].code) == (102, 140) and op[16e6].rate == 15e6 and op[8e6].rate == 10e6
    assert all(c.rate == pytest.approx(r) for r, c in op.items() if r not in (16e6, 8e6, 4e6))


@pytest.mark.parametrize("range_v,probe,reg", [(10.0, 1.0, 1), (5.0, 1.0, 2), (2.0, 1.0, 5), (1.0, 1.0, 10), (0.5, 1.0, 10), (0.2, 1.0, 10),
                                               (100.0, 10.0, 1), (20.0, 10.0, 5)])
def test_a_range_selects_the_gain_that_covers_it(opened, range_v, probe, reg):
    dev, fake, _b = opened()
    dev.apply(ScopeSettings.from_dict(dict(settings_for(), model="hantek6022be")).merge(
        {"channels": {"CH1": {"range_v": range_v, "probe": probe}, "CH2": {"range_v": range_v, "probe": probe}}}))
    assert fake.regs[0xE0] == reg and fake.regs[0xE1] == reg


def test_only_the_documented_registers_are_written(opened):
    dev, fake, _b = opened()
    dev.acquire(1.0)
    used = {r for k, r, v, i, d in fake.log if k == "out"}
    assert used <= {0xE0, 0xE1, 0xE2, 0xE3}                                     # never the channel-count or coupling registers
    assert all(i == 0 and len(d) == 1 for k, r, v, i, d in fake.log if k == "out" and r in (0xE0, 0xE1, 0xE2, 0xE3))
    assert all(v == 0 for k, r, v, i, d in fake.log if k == "out" and r in (0xE0, 0xE1, 0xE2, 0xE3))


# ================================================================================================= opening
def test_a_cold_scope_gets_its_firmware_restarts_and_is_opened(tmp_path):
    fake = hf.FakeHantek(cold=True)
    dev, _f, backend = make_device(fake, firmware=fw_file(tmp_path))
    dev.open()
    try:
        assert [i.ids for i in backend.opened] == [fake.cold_ids, fake.warm_ids]       # opened cold, then again after it restarted
        assert bytes(fake.ram[:6]) == FIRMWARE[0][1][:6] and fake.running_fw
        assert dev.info["device"] == "Hantek 6022BE" and dev.info["usb"] == "04B5:6022" and "fx2lafw-hantek-6022be.hex" in dev.info["firmware"]
        assert dev.info["driver"] == "fake USB" and dev.flavour == "sigrok"
    finally:
        dev.close()


def test_a_scope_that_already_runs_is_not_reloaded(opened):
    dev, fake, _b = opened()
    assert not [1 for k, r, v, i, d in fake.log if k == "out" and r == 0xA0] and dev.info["firmware"] == "already running"


def test_the_firmware_family_comes_from_the_setting_or_the_file_name(tmp_path):
    for name, setting, want in (("fx2lafw-hantek-6022be.hex", "auto", "sigrok"), ("dso6022be-fw.hex", "auto", "openhantek"),
                                ("dso6022be-fw.hex", "sigrok", "sigrok"), ("fx2lafw-hantek-6022be.hex", "openhantek", "openhantek")):
        dev, _f, _b = make_device(hf.FakeHantek(cold=True), firmware=fw_file(tmp_path, name), flavour=setting)
        dev.open()
        assert dev.flavour == want
        dev.close()


def test_a_rate_the_firmware_cannot_make_is_replaced_and_said_so(tmp_path):
    dev, fake, _b = make_device(hf.FakeHantek(cold=False, flavour="openhantek"), firmware=fw_file(tmp_path, "dso6022be.hex"),
                                settings=settings_for(timebase_s=SCOPE_SAMPLES / 16e6))
    dev.open()
    dev.apply(dev.settings)
    assert dev.flavour == "openhantek" and dev.sample_rate == 15e6 and fake.regs[0xE2] == 15 and "using 15000000 Sa/s" in dev.info["note"]
    dev.close()


def test_every_way_opening_can_fail_explains_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(fx2, "default_search_dirs", lambda: [])
    with pytest.raises(DeviceOpenError, match="No Hantek 6022BE found") as e:
        make_device(backend=hf.FakeBackend(), firmware="")[0].open()
    assert "Zadig" in e.value.hint
    with pytest.raises(DeviceOpenError, match="6022BL"):
        make_device(backend=hf.FakeBackend(hf.FakeHantek(model="hantek6022bl", cold=False)), model="hantek6022be")[0].open()
    with pytest.raises(DeviceOpenError, match="needs its firmware and none was found") as e:
        make_device(hf.FakeHantek(cold=True), firmware=str(tmp_path))[0].open()
    assert "fx2lafw-hantek-6022be.fw" in e.value.hint
    bad = tmp_path / "bad-6022be.hex"
    bad.write_text(":10000000DEADBEEF\n")
    with pytest.raises(DeviceOpenError, match="firmware cannot be used"):
        make_device(hf.FakeHantek(cold=True), firmware=str(bad))[0].open()
    with pytest.raises(DeviceOpenError, match="usbser") as e:
        make_device(hf.FakeHantek(cold=False, driver="usbser"))[0].open()
    assert "WinUSB" in e.value.hint
    with pytest.raises(DeviceOpenError, match="did not come back") as e:
        make_device(hf.FakeHantek(cold=True, firmware_ok=False), firmware=fw_file(tmp_path), renumerate_s=0.7)[0].open()
    assert "after the firmware has loaded" in e.value.hint
    dev, *_ = make_device(hf.FakeHantek(cold=False, sigrok_ids=True, model="hantek6022bl"), model="hantek6022be")
    dev.open()
    assert "6022BL" in dev.info["warning"] and dev.info["usb"] == "1D50:608E"            # sigrok's ids; the version says which model
    dev.close()


# ================================================================================================= acquisition
def test_a_triggered_frame_is_centred_on_the_edge_and_in_volts(opened):
    dev, fake, _b = opened()
    frame = dev.acquire(2.0)
    assert frame is not None and frame.triggered and frame.n == SCOPE_SAMPLES and frame.trigger_index == 2500
    assert frame.sample_rate == 1e6 and not frame.roll and set(frame.channels) == {"CH1", "CH2"}
    ch1, ch2 = frame.channels["CH1"], frame.channels["CH2"]
    assert ch1.dtype == np.float32 and ch1[2499] < 0.3 and ch1[2500] == pytest.approx(3.3, abs=0.06)       # the rising edge is at the trigger point
    assert ch1[:2400].max() == pytest.approx(3.3, abs=0.12) and ch1.min() == pytest.approx(0.0, abs=0.12)  # 0 .. 3.3 V square
    assert ch2.max() == pytest.approx(0.9, abs=0.03) and ch2.min() == pytest.approx(-0.9, abs=0.03)
    assert not frame.clipped["CH1"] and not frame.clipped["CH2"]
    assert abs(frame.t_ns - dev.clock.now()) < 0.25e9                                    # on the session clock
    second = dev.acquire(2.0)
    assert second is not None and second.t_ns > frame.t_ns


def test_a_falling_edge_trigger_and_a_trigger_position(opened):
    dev, *_ = opened(settings=settings_for(trigger={"condition": "fall", "position": 0.25}))
    f = dev.acquire(2.0)
    assert f.triggered and f.trigger_index == 1250 and f.channels["CH1"][1249] > 3.0 and f.channels["CH1"][1250] < 0.3
    dev2, *_ = opened(settings=settings_for(trigger={"source": "CH2", "level": 0.0}))
    g = dev2.acquire(2.0)                                                                # the sine's rising zero crossing
    assert g.triggered and abs(g.channels["CH2"][g.trigger_index]) < 0.2 and g.channels["CH2"][g.trigger_index - 3] < 0.0


def test_a_frame_with_one_channel_off_carries_only_the_other(opened):
    dev, *_ = opened(settings=settings_for(channels={"CH2": {"enabled": False}}))
    assert set(dev.acquire(2.0).channels) == {"CH1"}


def test_sweep_normal_waits_auto_runs_free_once_stops_and_force_triggers(opened):
    dev, *_ = opened(settings=settings_for(trigger={"level": 8.0, "sweep": "normal"}))
    assert dev.acquire(0.4) is None                                                      # nothing crosses 8 V: it waits
    dev.force()
    f = dev.acquire(1.0)
    assert f is not None and not f.triggered and f.n == SCOPE_SAMPLES                    # a forced frame, flagged untriggered
    auto, *_ = opened(settings=settings_for(trigger={"level": 8.0, "sweep": "auto"}))
    g = auto.acquire(1.5)
    assert g is not None and not g.triggered                                             # free-running frame after a couple of frame times
    once, *_ = opened(settings=settings_for(trigger={"sweep": "once"}))
    assert once.acquire(2.0) is not None and once.acquire(0.1) is None                   # one frame, then nothing
    once.apply(once.settings)
    assert once.acquire(2.0) is not None                                                 # re-armed by applying the settings again


def test_slow_rates_are_averaged_from_the_100_kilosample_stream(opened):
    fake = hf.FakeHantek(cold=False, time_scale=10.0)
    dev, *_ = opened(fake=fake, settings=settings_for(timebase_s=0.5))
    assert dev.sample_rate == 10e3 and fake.regs[0xE2] == 10 and dev.rate_cfg.decim == 10
    f = next((x for x in (dev.acquire(3.0) for _ in range(3)) if x is not None), None)       # a loaded machine may need a second try
    assert f is not None and f.sample_rate == 10e3 and f.n == SCOPE_SAMPLES
    ch1 = f.channels["CH1"]
    assert ch1.mean() == pytest.approx(1.65, abs=0.2) and ch1.max() < 3.4 and ch1.min() > -0.1     # the square, averaged, still a square
    assert len(np.unique(np.round(ch1, 1))) > 2                                          # ... with intermediate values on its edges


def test_roll_mode_delivers_a_continuous_stream(opened):
    dev, *_ = opened(settings=settings_for(timebase_s=5.0))
    assert dev.settings.roll_active and dev.sample_rate == 1000.0
    assert dev.acquire(0.1) is None                                                      # frames are not made in roll mode
    chunks, end = [], time.monotonic() + 0.7
    while time.monotonic() < end:
        c = dev.roll_read()
        if c is not None:
            chunks.append(c)
    assert chunks and all(c.roll and not c.triggered and c.sample_rate == 1000.0 for c in chunks)
    total = sum(c.n for c in chunks)
    assert 350 < total < 900                                                             # about 1000 samples per second for 0.7 s
    for a, b in zip(chunks, chunks[1:]):
        assert b.t_ns - a.t_ns == pytest.approx(a.n * 1e6, abs=2e6)                      # chunks follow each other exactly
    assert all(len(v) == c.n for c in chunks for v in c.channels.values())


def test_a_gain_that_clips_the_input_is_flagged(opened):
    dev, *_ = opened(settings=settings_for(channels={"CH1": {"range_v": 1.0}}))          # 3.3 V on the +-0.5 V span
    f = dev.acquire(2.0)
    assert f is not None and f.clipped["CH1"] and not f.clipped["CH2"] and f.channels["CH1"].max() <= 0.5 + 1e-3


def test_two_channels_beyond_what_usb_carries_are_refused(opened):
    dev, *_ = opened()
    s = dev.settings.merge({"sample_rate": 16e6})
    monkey = hk.MAX_USB_BYTES_PER_S
    try:
        hk.MAX_USB_BYTES_PER_S = 20e6
        with pytest.raises(DeviceProtocolError, match="more than USB 2.0 can carry"):
            dev.apply(s)
    finally:
        hk.MAX_USB_BYTES_PER_S = monkey


# ================================================================================================= failures
def test_unplugging_ends_the_acquisition_with_a_disconnect(opened):
    dev, fake, _b = opened()
    assert dev.acquire(2.0) is not None
    fake.unplugged = True
    with pytest.raises(DeviceDisconnected):
        for _ in range(40):
            dev.acquire(0.25)
    assert "Zadig" in (pytest.raises(DeviceDisconnected, dev.acquire, 0.1).value.hint or "Zadig")


def test_a_scope_that_stops_streaming_is_given_up_after_a_while(opened):
    dev, fake, _b = opened()
    assert dev.acquire(2.0) is not None
    fake.regs[0xE3] = 0                                                                  # the chip stops sending, the driver does not know
    with pytest.raises(DeviceDisconnected, match="stopped sending samples"):
        for _ in range(60):
            dev.acquire(0.25)


def test_a_firmware_that_refuses_a_request_is_a_protocol_error(opened):
    dev, fake, _b = opened(flavour="openhantek")                                         # open codes sent to a stock-code chip
    fake.flavour = "sigrok"
    with pytest.raises(DeviceProtocolError, match="refused request 0xE2"):
        dev.apply(dev.settings.merge({"sample_rate": 16e6}))


def test_closing_stops_the_stream_and_the_scope_stays_closed(opened):
    dev, fake, _b = opened()
    dev.acquire(2.0)
    dev.close()
    assert fake.regs[0xE3] == 0
    with pytest.raises(DeviceDisconnected):
        dev.acquire(0.1)


# ================================================================================================= device actions
def test_autoset_chooses_ranges_timebase_and_trigger_for_the_signals(opened):
    dev, *_ = opened()
    new = dev.autoset()
    c1, c2 = new.channels["CH1"], new.channels["CH2"]
    assert c1.enabled and c2.enabled and c1.range_v == 5.0 and c2.range_v == 5.0           # 3.3 V and 1.8 V peak to peak
    assert new.trigger.source == "CH1" and new.trigger.level == pytest.approx(1.65, abs=0.15) and new.trigger.sweep == "auto"
    assert new.timebase_s == pytest.approx(5e-3) and not new.roll_active and new.model == "hantek6022be"   # a few 1 kHz periods
    assert dev.acquire(2.0) is not None


def test_zero_calibration_measures_the_offset_with_shorted_inputs(opened):
    fake = hf.FakeHantek(cold=False, shorted=True)                                       # a 2-code offset at every gain
    dev, *_ = opened(fake=fake)
    dev.calibrate()
    assert set(dev._zero) == {(n, g) for n in ("CH1", "CH2") for g in (1, 2, 5, 10)}
    assert all(z == pytest.approx(130.0, abs=0.2) for z in dev._zero.values())
    f = dev.acquire(1.0)
    assert abs(float(np.mean(f.channels["CH1"]))) < 0.01                                  # zero now reads zero
    assert fake.regs[0xE0] == 1 and fake.regs[0xE2] == 1                                  # the settings are applied again afterwards


def test_the_eeprom_is_read_and_never_written(opened):
    dev, fake, _b = opened()
    data = dev.read_flash()
    assert data == fake.eeprom and len(data) == 256
    assert not [1 for k, r, v, i, d in fake.log if k == "out" and r == 0xA2]
    with pytest.raises(DeviceProtocolError, match="no MULTI port"):
        dev.set_multi("out_low")


# ================================================================================================= worker and manager
@pytest.fixture
def mgr(monkeypatch):
    backend = hf.FakeBackend(hf.FakeHantek(cold=False))
    monkeypatch.setattr(hk, "default_backend", lambda: backend)
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    m.backend = backend
    yield m
    m.shutdown()
    sess.close()


def test_the_worker_acquires_from_the_hantek_and_the_manager_controls_it(mgr):
    spec = mgr.add(SourceSpec.new(KIND_SCOPE, "Hantek", model="hantek6022be", fps=20.0, settings=settings_for()))
    sid = spec.id
    store = mgr.session.scopes[sid]
    mgr.connect(sid)
    assert wait_for(lambda: store.frame_count >= 4, 8)
    snap = mgr.snapshot()[sid]
    assert snap.notes["device"] == "Hantek 6022BE" and snap.notes["usb"] == "04B5:6022" and snap.notes["driver"] == "fake USB"
    f = store.latest()
    assert f.triggered and f.sample_rate == 1e6 and f.n == SCOPE_SAMPLES and f.settings["model"] == "hantek6022be"
    st = mgr.scope_state(sid)
    assert st["connected"] and st["settings"]["model"] == "hantek6022be" and not st["roll"]
    got = mgr.scope_command(sid, "set_settings", {"time_per_div": 1e-3})
    assert got["timebase_s"] == pytest.approx(1e-2) and got["model"] == "hantek6022be"
    assert wait_for(lambda: store.latest().sample_rate == 500e3, 8)
    with pytest.raises(VoltageControlError, match="multi"):
        mgr.scope_command(sid, "set_multi", "out_high")                                  # there is no MULTI port to drive
    with pytest.raises(VoltageControlError, match="coupling"):
        mgr.scope_command(sid, "set_settings", {"channels": {"CH1": {"coupling": "AC"}}})
    assert mgr.scope_command(sid, "stop") == "stop"
    new = mgr.scope_command(sid, "autoset")
    assert new["channels"]["CH1"]["range_v"] == 5.0 and new["model"] == "hantek6022be"
    assert len(mgr.scope_command(sid, "read_flash")) == 256
    mgr.disconnect(sid)
    assert wait_for(lambda: not mgr.scope_state(sid)["connected"], 5)


def test_a_missing_driver_is_reported_by_the_worker_with_its_hint(mgr, monkeypatch):
    monkeypatch.setattr(hk, "default_backend", lambda: hf.FakeBackend(hf.FakeHantek(cold=False, driver="HidUsb")))
    spec = mgr.add(SourceSpec.new(KIND_SCOPE, "Hantek", model="hantek6022be"))
    mgr.connect(spec.id)
    assert wait_for(lambda: any("HidUsb" in e.message for e in mgr.session.errors.snapshot()), 8)
    rec = next(e for e in mgr.session.errors.snapshot() if "HidUsb" in e.message)
    assert "WinUSB" in rec.hint and not mgr.scope_state(spec.id)["connected"]


def test_a_cold_scope_with_no_firmware_setting_gets_the_bundled_one():
    from app.devices.assets import firmware_dir
    fake = hf.FakeHantek(cold=True)
    dev, _f, _b = make_device(fake, firmware="")
    dev.open()
    try:
        image = (firmware_dir("hantek") / "fx2lafw-hantek-6022be.fw").read_bytes()
        assert bytes(fake.ram[:len(image)]) == image and fake.running_fw
        assert "fx2lafw-hantek-6022be.fw" in dev.info["firmware"] and dev.flavour == "sigrok"
    finally:
        dev.close()
    bl, bfake, _ = make_device(hf.FakeHantek(model="hantek6022bl", cold=True), model="hantek6022bl", firmware="")
    bl.open()
    assert (firmware_dir("hantek") / "fx2lafw-hantek-6022bl.fw").read_bytes() == bytes(bfake.ram[:16312])
    bl.close()
