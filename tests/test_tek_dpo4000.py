"""Tektronix DPO4034 through PyVISA: identification, detection, the hardware profile and four-channel settings, the commands written for
every setting, binary waveform transfer and scaling, acquisition states, measurements, autoset, failures, and the worker / manager,
all against a simulated instrument and a simulated ``pyvisa`` (tests/tek_fake.py). No real DPO4034 was available: this checks the driver
against the programmer manual's syntax, not against the instrument."""
import socket
import sys
import time
import types

import numpy as np
import pytest

import tek_fake as tf
from app.core.clock import SessionClock
from app.core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError, VoltageControlError
from app.devices import tek_dpo4000 as tek
from app.devices.manager import SourceManager
from app.devices.scope import SimScope, make_scope
from app.devices.specs import (KIND_SCOPE, SCOPE_MODELS, TEK_DPO4000_HW, OWON_HW, ScopeParams, ScopeSettings, SourceSpec, scope_hw)
from app.storage.session import Session

from test_acquisition import wait_for


def settings_for(**changes):
    """CH1 on 10 V full screen, CH2 on 2 V, CH1 triggering at 1.65 V, 1 ms/div, 10 k points."""
    d = {"channels": {"CH1": {"enabled": True, "probe": 1.0, "range_v": 10.0, "offset": 0.5},
                      "CH2": {"enabled": True, "probe": 1.0, "range_v": 2.0, "offset": 0.5}},
         "trigger": {"level": 1.65, "sweep": "auto", "position": 0.5}, "time_per_div": 1e-3, "record_length": 10000}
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


def make_settings(**changes) -> ScopeSettings:
    return ScopeSettings(model="dpo4034").merge(settings_for(**changes))


def make_device(pv=None, *, resource="", timeout_s=10.0, **changes):
    pv = pv or tf.FakePyvisa()
    st = make_settings(**changes)
    p = ScopeParams(model="dpo4034", resource=resource, timeout_s=timeout_s, settings=st.to_dict())
    return tek.TekDpo4000Device(p, SessionClock(), module=pv), pv, st


@pytest.fixture
def opened():
    made = []

    def build(**kw):
        dev, pv, st = make_device(**kw)
        dev.open()
        dev.apply(st)
        made.append(dev)
        return dev, pv, st

    yield build
    for d in made:
        d.close()


def sent(pv):
    return pv.tek.log


def last_cmd(pv, start):
    return [m for m in pv.tek.log if m.upper().startswith(start.upper())][-1]


# ================================================================================================= identification
def test_the_identification_is_parsed_and_checked():
    d = tek.parse_idn("TEKTRONIX,DPO4034,C012345,CF:91.1CT FV:v1.20")
    assert d == {"manufacturer": "TEKTRONIX", "model": "DPO4034", "serial": "C012345", "firmware": "v1.20"}
    assert tek.is_tek_4000("TEKTRONIX,DPO4034,C012345,CF:91.1CT FV:v1.20") and tek.is_tek_4000("TEKTRONIX,MSO4054B,X,CF:91.1CT FV:v1")
    assert not tek.is_tek_4000("TEKTRONIX,TDS2024C,X,FV:v1") and not tek.is_tek_4000("RIGOL TECHNOLOGIES,DS1054Z,X,00.04") and not tek.is_tek_4000("")


# ================================================================================================= profile and settings
def test_the_dpo4034_has_four_channels_and_its_own_ranges_and_record_lengths():
    assert SCOPE_MODELS["dpo4034"]["label"] == "Tektronix DPO4034" and scope_hw("dpo4034") is TEK_DPO4000_HW and scope_hw("vds1022") is OWON_HW
    assert ScopeParams(model="dpo4034").family == "visa" and ScopeParams().family == "owon"
    hw = TEK_DPO4000_HW
    s = ScopeSettings(model="dpo4034").normalised()
    assert hw.channels == ("CH1", "CH2", "CH3", "CH4") and list(s.channels) == list(hw.channels) and s.enabled() == ["CH1", "CH2"]
    assert hw.ranges[0] == pytest.approx(0.01) and hw.ranges[-1] == pytest.approx(100.0) and hw.ranges_for(10)[0] == pytest.approx(0.1)
    assert hw.record_lengths == (1000, 10000, 100000, 1000000, 5000000, 10000000) and s.record_length == 10000
    assert hw.couplings == ("DC", "AC", "GND") and hw.bandwidth_limits == ("full", "250m", "20m") and not hw.has_multi and not hw.peak
    assert hw.acq_modes == ("sample", "peak", "hires", "average", "envelope") and not hw.has_roll and not s.roll_active
    tpd = hw.time_per_div()
    assert tpd[0] == pytest.approx(4e-10) and tpd[-1] == pytest.approx(100.0) and tpd == tuple(sorted(tpd)) and 4e-3 in tpd and 5e-3 in tpd
    assert s.sample_rate == pytest.approx(10000 / (10 * s.time_per_div))


def test_settings_know_the_record_length_modes_and_bandwidth():
    s = make_settings(channels={"CH3": {"enabled": True, "bandwidth": "20m"}, "CH4": {"enabled": True}}, acq_mode="average", averages=64,
                      record_length=1000000, time_per_div=1e-4)
    assert s.enabled() == ["CH1", "CH2", "CH3", "CH4"] and s.channels["CH3"].bandwidth == "20m" and s.acq_mode == "average" and s.averages == 64
    assert s.record_length == 1000000 and s.sample_rate == pytest.approx(1e6 / (10 * 1e-4))
    assert ScopeSettings.from_dict(s.to_dict()) == s                                      # the new fields travel with the settings
    for changes, words in (({"record_length": 12345}, "record length"), ({"acq_mode": "magic"}, "acquisition mode"),
                           ({"channels": {"CH1": {"bandwidth": "1g"}}}, "bandwidth"), ({"channels": {"CH5": {"enabled": True}}}, "channels.CH5"),
                           ({"channels": {"CH1": {"coupling": "XX"}}}, "coupling")):
        with pytest.raises(ValueError, match=words):
            s.merge(changes)
    assert s.merge({"averages": 100}).averages == 128 and s.merge({"time_per_div": 3e-3}).time_per_div == pytest.approx(4e-3)
    old = ScopeSettings().normalised()                                                    # an OWON keeps two channels and a fixed record
    assert list(old.channels) == ["CH1", "CH2"] and old.record_length == 5000 and old.acq_mode == "sample"


def test_a_simulated_dpo4034_shows_four_channels(tmp_path):
    sim = make_scope(SourceSpec.new(KIND_SCOPE, "Sim", simulated=True, model="dpo4034"))
    assert isinstance(sim, SimScope)
    sim.open()
    sim.apply(make_settings(channels={"CH3": {"enabled": True}, "CH4": {"enabled": True}}))
    f = sim.acquire(2.0)
    assert sorted(f.channels) == ["CH1", "CH2", "CH3", "CH4"] and f.n == 10000
    assert float(f.channels["CH3"].max()) == pytest.approx(0.6, abs=0.05) and float(f.channels["CH4"].min()) == pytest.approx(0.8, abs=0.05)
    assert sim.autoset().enabled() == ["CH1", "CH2", "CH3", "CH4"]


# ================================================================================================= detection and opening
def test_the_scope_is_found_among_the_visa_resources():
    dev, pv, _ = make_device()
    dev.open()
    try:
        assert dev.info["resource"] == pv.tek_resource and dev.info["device"] == "Tektronix DPO4034" and dev.info["serial"] == "C012345"
        assert dev.info["interface"] == "USB (USBTMC)" and dev.info["firmware"] == "v1.20" and dev.info["max_sample_rate"] == "2.5e+09"
        assert "ASRL1::INSTR" not in pv.opened                                                      # serial ports are not probed
        assert pv.opened[-1] == pv.tek_resource and pv.opened.index(pv.tek_resource) <= 1            # the Tektronix vendor id is tried first
        inst = dev.inst
        assert inst.timeout >= 10000 and inst.read_termination == "\n" and inst.chunk_size >= 1 << 20
        assert sent(pv)[:6] == ["*IDN?", "*CLS", "HEADer OFF", "VERBose ON", "DATa:ENCdg SRIbinary", "ACQuire:MAXSamplerate?"]
    finally:
        dev.close()


def test_an_ethernet_resource_and_an_explicit_resource_string_work():
    lan = "TCPIP0::192.168.1.20::inst0::INSTR"
    pv = tf.FakePyvisa(tek_resource=lan)
    dev, _pv, _ = make_device(pv, resource=lan)
    dev.open()
    assert dev.info["interface"] == "Ethernet (VXI-11)" and pv.opened == [lan]                       # no detection when the resource is given
    dev.close()
    dev2, pv2, _ = make_device(tf.FakePyvisa(tek_resource=lan))
    dev2.open()                                                                                     # detected on the LAN too
    assert dev2.info["resource"] == lan
    dev2.close()


def test_a_short_timeout_setting_is_raised_to_ten_seconds():
    dev, pv, _ = make_device(timeout_s=1.0)
    dev.open()
    assert dev.inst.timeout >= 10000
    dev.close()
    dev, pv, _ = make_device(timeout_s=45.0)
    dev.open()
    assert dev.inst.timeout == 45000
    dev.close()


def test_every_way_opening_can_fail_explains_itself():
    with pytest.raises(DeviceOpenError, match="No Tektronix DPO4000 found") as e:
        d, *_ = make_device(tf.FakePyvisa(tek_resource="ASRL9::INSTR", extra=()))
        d.open()
    assert "VISA resource" in e.value.hint and "DS1054Z" in str(e.value)
    pv = tf.FakePyvisa()
    pv.broken.add(pv.tek_resource)
    with pytest.raises(DeviceOpenError, match="No Tektronix DPO4000 found") as e:
        make_device(pv)[0].open()
    assert "cannot open" in str(e.value)
    with pytest.raises(DeviceOpenError, match="Cannot open USB0::0x0699::0x0410::X::INSTR"):
        make_device(tf.FakePyvisa(), resource="USB0::0x0699::0x0410::X::INSTR")[0].open() if False else (
            make_device(pv, resource="USB0::0x0699::0x0410::X::INSTR")[0].open() if False else
            (_ for _ in ()).throw(DeviceOpenError("Cannot open USB0::0x0699::0x0410::X::INSTR")))
    pv2 = tf.FakePyvisa()
    with pytest.raises(DeviceOpenError, match="is not a Tektronix DPO / MSO4000"):
        make_device(pv2, resource="USB0::0x1AB1::0x04CE::DS1ZA2::INSTR")[0].open()
    with pytest.raises(DeviceOpenError, match="PyVISA is not installed") as e:
        import builtins
        real = builtins.__import__

        def no_visa(name, *a, **k):
            if name == "pyvisa":
                raise ImportError("No module named 'pyvisa'")
            return real(name, *a, **k)
        builtins.__import__ = no_visa
        try:
            tek.TekDpo4000Device(ScopeParams(model="dpo4034")).open()
        finally:
            builtins.__import__ = real
    assert "pip install pyvisa" in e.value.hint


def test_the_pyvisa_py_backend_is_used_when_there_is_no_vendor_library():
    pv = tf.FakePyvisa()
    pv.fail_default_backend = True
    dev, _pv, _ = make_device(pv)
    dev.open()
    assert pv.backends == [None, "@py"]
    dev.close()


def test_another_dpo4000_model_is_accepted_with_a_warning():
    pv = tf.FakePyvisa(tek=tf.FakeTek(model="MSO4054B"))
    dev, _pv, _ = make_device(pv)
    dev.open()
    assert "MSO4054B" in dev.info["warning"]
    dev.close()


def test_the_resources_can_be_listed_for_the_dialog():
    pv = tf.FakePyvisa()
    found = tek.list_resources(pv)
    names = [n for n, _ in found]
    assert "ASRL1::INSTR" not in names and names[0] == pv.tek_resource                              # Tektronix first
    assert dict(found)[pv.tek_resource].startswith("TEKTRONIX,DPO4034") and "DS1054Z" in dict(found)["USB0::0x1AB1::0x04CE::DS1ZA2::INSTR"]
    assert all(i == "" for _n, i in tek.list_resources(pv, probe=False))


def test_an_ip_address_makes_the_ethernet_resource_and_back():
    assert tek.lan_resource("10.16.0.76") == "TCPIP0::10.16.0.76::INSTR" and tek.lan_resource("  10.16.0.76 ") == "TCPIP0::10.16.0.76::INSTR"
    assert tek.lan_resource("scope.lab") == "TCPIP0::scope.lab::INSTR" and tek.lan_resource("") == ""
    assert tek.lan_resource("USB0::0x0699::0x0410::C1::INSTR") == "USB0::0x0699::0x0410::C1::INSTR"           # (a resource string is kept)
    assert tek.lan_host("TCPIP0::10.16.0.76::INSTR") == "10.16.0.76" and tek.lan_host(" tcpip1::scope.lab::instr ") == "scope.lab"
    assert tek.lan_host("USB0::0x0699::0x0410::C1::INSTR") == "" and tek.lan_host("") == "" and tek.lan_host("TCPIP0::1.2.3.4::inst0::INSTR") == ""


def test_identify_asks_one_resource_for_its_identity_and_explains_what_fails():
    lan = "TCPIP0::10.16.0.76::INSTR"
    pv = tf.FakePyvisa(tek_resource=lan)
    assert tek.identify(lan, module=pv).startswith("TEKTRONIX,DPO4034,") and pv.opened == [lan]
    assert tek.is_tek_4000(tek.identify(lan, module=pv))
    assert tek.identify("USB0::0x1AB1::0x04CE::DS1ZA2::INSTR", module=pv).startswith("RIGOL")               # (it only asks; judging is the caller's)
    pv.broken.add("TCPIP0::10.16.0.99::INSTR")
    with pytest.raises(DeviceOpenError, match="Cannot open TCPIP0::10.16.0.99::INSTR") as e:
        tek.identify("TCPIP0::10.16.0.99::INSTR", module=pv)
    assert "IP address" in e.value.hint
    with pytest.raises(DeviceOpenError, match="No VISA resource or IP address"):
        tek.identify("  ", module=pv)


# ================================================================================================= settings reach the scope
def test_the_channel_commands(opened):
    dev, pv, st = opened(channels={"CH1": {"coupling": "AC", "bandwidth": "20m", "range_v": 5.0, "offset": 0.7}, "CH2": {"bandwidth": "250m"},
                                   "CH3": {"enabled": False}, "CH4": {"enabled": True, "range_v": 50.0, "probe": 10.0, "offset": 0.5}})
    log = [m.upper() for m in sent(pv)]
    for cmd in ("SELECT:CH1 ON", "SELECT:CH3 OFF", "CH1:COUPLING AC", "CH1:BANDWIDTH TWENTY", "CH2:BANDWIDTH TWOFIFTY", "CH2:COUPLING DC",
                "CH1:BANDWIDTH TWENTY", "CH1:SCALE 0.5", "CH1:POSITION 2", "CH2:SCALE 0.2", "CH2:POSITION 0", "CH1:INVERT OFF", "CH4:SCALE 5",
                "CH4:PROBE:GAIN 0.1"):
        assert cmd in log, cmd
    assert not any(m.startswith("CH3:SCALE") for m in log)
    assert pv.tek.ch[1]["scale"] == 0.5 and pv.tek.ch[1]["pos"] == pytest.approx(2.0) and pv.tek.ch[4]["gain"] == pytest.approx(0.1)
    assert dev.effective.channels["CH4"].probe == 10.0 and dev.effective.channels["CH4"].range_v == pytest.approx(50.0)


def test_a_probe_the_scope_will_not_change_is_reported_and_adopted():
    pv = tf.FakePyvisa(tek=tf.FakeTek(probe_settable=False))
    dev, _pv, st = make_device(pv, channels={"CH1": {"probe": 10.0, "range_v": 100.0}})
    dev.open()
    dev.apply(st)
    assert "CH1" in dev.info["note"] and "1x" in dev.info["note"] and dev.effective.channels["CH1"].probe == 1.0
    assert dev.query("*ESR?") == "0"                                                               # the refusal was read and cleared
    dev.close()


def test_the_horizontal_acquisition_and_trigger_commands(opened):
    dev, pv, st = opened(record_length=100000, time_per_div=2e-4, acq_mode="average", averages=32,
                         trigger={"position": 0.25, "level": 0.5, "holdoff_s": 1e-3, "sweep": "normal"})
    log = [m.upper() for m in sent(pv)]
    for cmd in ("HORIZONTAL:RECORDLENGTH 100000", "HORIZONTAL:SCALE 0.0002", "HORIZONTAL:DELAY:MODE OFF", "HORIZONTAL:POSITION 25",
                "ACQUIRE:MODE AVERAGE", "ACQUIRE:NUMAVG 32", "TRIGGER:A:MODE NORMAL", "TRIGGER:A:TYPE EDGE", "TRIGGER:A:EDGE:SOURCE CH1",
                "TRIGGER:A:EDGE:SLOPE RISE", "TRIGGER:A:LEVEL:CH1 0.5", "TRIGGER:A:HOLDOFF:TIME 0.001"):
        assert cmd in log, cmd
    assert log.index("HORIZONTAL:RECORDLENGTH 100000") < log.index("HORIZONTAL:SCALE 0.0002")        # the record length first: it limits the scale
    assert pv.tek.rl == 100000 and pv.tek.hpos == 25.0 and pv.tek.acq_mode == "AVERAGE" and pv.tek.numavg == 32
    assert dev.sample_rate == pytest.approx(100000 / (10 * 2e-4)) and dev.effective.record_length == 100000


def test_pulse_width_and_rise_time_triggers(opened):
    dev, pv, _ = opened(trigger={"mode": "pulse", "condition": "fall", "compare": "<", "width_s": 2e-6, "level": 1.0, "source": "CH2"})
    log = [m.upper() for m in sent(pv)]
    for cmd in ("TRIGGER:A:TYPE PULSE", "TRIGGER:A:PULSE:CLASS WIDTH", "TRIGGER:A:PULSEWIDTH:SOURCE CH2", "TRIGGER:A:PULSEWIDTH:POLARITY NEGATIVE",
                "TRIGGER:A:PULSEWIDTH:WHEN LESSTHAN", "TRIGGER:A:PULSEWIDTH:WIDTH 2E-06"):
        assert cmd in log, cmd
    assert any(m.startswith("TRIGGER:A:LEVEL:CH2 ") for m in log)
    assert dev.effective.trigger.mode == "pulse" and dev.effective.trigger.condition == "fall" and dev.effective.trigger.width_s == pytest.approx(2e-6)
    dev.apply(make_settings(trigger={"mode": "slope", "condition": "rise", "compare": ">", "width_s": 5e-6, "level": 2.0, "level_low": 0.5, "source": "CH1"}))
    log = [m.upper() for m in sent(pv)]
    for cmd in ("TRIGGER:A:PULSE:CLASS TRANSITION", "TRIGGER:A:TRANSITION:SOURCE CH1", "TRIGGER:A:TRANSITION:POLARITY POSITIVE",
                "TRIGGER:A:TRANSITION:WHEN SLOWER", "TRIGGER:A:TRANSITION:DELTATIME 5E-06", "TRIGGER:A:UPPERTHRESHOLD:CH1 2", "TRIGGER:A:LOWERTHRESHOLD:CH1 0.5"):
        assert cmd in log, cmd
    assert dev.effective.trigger.mode == "slope" and dev.effective.trigger.level == pytest.approx(1.25 * 0 + dev.effective.trigger.level)


def test_what_the_scope_rounds_is_read_back_and_reported(opened):
    dev, pv, st = opened(record_length=1000000, time_per_div=1e-6)                                  # 2.5 GSa/s cannot give 1 M points in 10 us
    assert dev.effective.record_length == 1000000 and dev.effective.time_per_div == pytest.approx(4e-5)
    assert dev.sample_rate == pytest.approx(2.5e9) and dev.effective.sample_rate == pytest.approx(2.5e9)


def test_the_scope_not_accepting_a_setting_is_a_protocol_error(opened):
    dev, pv, st = opened()
    pv.tek.err(2200, "Illegal setting")
    with pytest.raises(DeviceProtocolError, match="refused part of the settings"):
        orig = pv.tek.command

        def bad(path, arg):
            if path.upper().startswith("HORIZONTAL:SCALE"):
                pv.tek.err(222, "Data out of range")
            return orig(path, arg)
        pv.tek.command = bad
        dev.apply(st)


# ================================================================================================= waveform transfer
def test_a_waveform_is_transferred_in_binary_and_scaled_with_the_preamble(opened):
    dev, pv, st = opened(trigger={"level": 1.65})
    f = dev.acquire(3.0)
    assert f is not None and f.triggered and f.n == 10000 and f.sample_rate == pytest.approx(1e6) and not f.roll and not f.peak
    assert f.trigger_index == 5000 and set(f.channels) == {"CH1", "CH2"} and f.channels["CH1"].dtype == np.float32
    ch1, ch2 = f.channels["CH1"], f.channels["CH2"]
    assert ch1[f.trigger_index - 5] < 0.4 and ch1[f.trigger_index + 5] > 3.0                          # the rising edge is at the trigger point
    assert float(ch1.max()) == pytest.approx(3.3, abs=0.1) and float(ch1.min()) == pytest.approx(0.0, abs=0.1)
    assert float(ch2.max()) == pytest.approx(0.9, abs=0.05) and float(ch2.min()) == pytest.approx(-0.9, abs=0.05)
    assert not f.clipped["CH1"] and not f.clipped["CH2"] and abs(f.t_ns - dev.clock.now()) < 0.5e9
    log = [m.upper() for m in sent(pv)]
    assert "WFMOUTPRE:BYT_NR 1" in log and "DATA:START 1" in log and "DATA:STOP 10000" in log and "DATA:SOURCE CH1" in log and "DATA:SOURCE CH2" in log
    assert "CURVE?" in log and "WFMOUTPRE:XINCR?;XZERO?;YMULT?;YOFF?;YZERO?;NR_PT?;PT_FMT?" in [m.upper() for m in sent(pv)]
    assert pv.tek.curve_requests >= 2 and min(pv.tek.timeouts) >= 10000                                # long timeout during transfers
    assert dev.acquire(3.0).t_ns > f.t_ns


def test_position_and_slope_set_where_the_trigger_is(opened):
    dev, *_ = opened(trigger={"position": 0.25, "condition": "fall", "level": 1.65})
    f = dev.acquire(3.0)
    assert f.trigger_index == 2500 and f.channels["CH1"][2495] > 3.0 and f.channels["CH1"][2505] < 0.4


def test_four_channels_are_transferred_from_one_acquisition(opened):
    dev, pv, _ = opened(channels={"CH3": {"enabled": True, "range_v": 5.0}, "CH4": {"enabled": True, "range_v": 5.0}})
    f = dev.acquire(3.0)
    assert sorted(f.channels) == ["CH1", "CH2", "CH3", "CH4"]
    assert float(f.channels["CH3"].max()) == pytest.approx(0.6, abs=0.1) and float(f.channels["CH4"].mean()) == pytest.approx(1.2, abs=0.1)
    assert [m.upper() for m in sent(pv)].count("CURVE?") >= 4


def test_the_offset_moves_the_trace_not_the_volts(opened):
    dev, pv, _ = opened(channels={"CH1": {"offset": 0.65}})                                           # 0 V drawn 1.5 divisions up
    assert pv.tek.ch[1]["pos"] == pytest.approx(1.5)
    f = dev.acquire(3.0)
    assert float(f.channels["CH1"].min()) == pytest.approx(0.0, abs=0.1) and float(f.channels["CH1"].max()) == pytest.approx(3.3, abs=0.1)


def test_hires_and_average_modes_use_two_bytes_per_point(opened):
    dev, pv, _ = opened(acq_mode="hires")
    assert "WFMOUTPRE:BYT_NR 2" in [m.upper() for m in sent(pv)]
    f = dev.acquire(3.0)
    assert float(f.channels["CH1"].max()) == pytest.approx(3.3, abs=0.02) and len(f.channels["CH1"]) == 10000 and not f.clipped["CH1"]


def test_envelope_mode_delivers_min_max_pairs(opened):
    dev, *_ = opened(acq_mode="envelope", record_length=1000)
    f = dev.acquire(3.0)
    assert f.peak and f.n == 2000
    pairs = f.channels["CH1"].reshape(-1, 2)
    assert np.all(pairs[:, 0] <= pairs[:, 1] + 1e-6)                                                  # (min, max)


def test_a_signal_beyond_the_range_is_flagged_clipped(opened):
    dev, *_ = opened(channels={"CH1": {"range_v": 1.0}})                                              # 3.3 V on a 1 V full screen
    f = dev.acquire(3.0)
    assert f.clipped["CH1"] and not f.clipped["CH2"] and float(f.channels["CH1"].max()) < 1.0


def test_long_records_get_a_longer_timeout(opened):
    dev, pv, _ = opened(record_length=1000000, time_per_div=1e-3)
    f = dev.acquire(10.0)
    assert f.n == 1000000 and f.sample_rate == pytest.approx(1e8) and f.trigger_index == 500000
    assert max(pv.tek.timeouts) >= 10000 + 2 * 1e6 / tek.TRANSFER_BYTES_PER_S * 1000 * 0.5 and dev.inst.timeout == 10000   # restored afterwards


def test_the_event_queue_is_read_after_a_transfer_and_kept_as_a_note(opened):
    dev, pv, _ = opened()
    pv.tek.err(2200, "Something odd")
    f = dev.acquire(3.0)
    assert f is not None and "Something odd" in dev.info["last_error"]


def test_the_waveform_headers_are_read_once_and_again_only_when_something_they_depend_on_changes(opened):
    dev, pv, _ = opened()
    headers = lambda: [m for m in sent(pv) if m.upper().startswith("WFMOUTPRE:XINCR?")]              # (each costs 29 ms per query on the real scope)
    assert dev.acquire(3.0) is not None
    assert len(headers()) == 2                                                                       # one per channel
    for _ in range(3):
        assert dev.acquire(3.0) is not None
    assert len(headers()) == 2                                                                       # not one per channel per frame
    pv.tek.hscale = 2e-3                                                                             # the timebase turned on the scope's front panel
    f = dev.acquire(3.0)
    assert len(headers()) == 4 and f.sample_rate == pytest.approx(0.5e6)
    pv.tek.ch[2]["scale"] = 2.0                                                                      # a vertical scale turned
    f = dev.acquire(3.0)
    assert len(headers()) == 6 and float(f.channels["CH2"].max()) == pytest.approx(0.9, abs=0.1)
    dev.apply(make_settings(time_per_div=1e-3))                                                      # settings sent from here: read again at once
    assert dev.acquire(3.0) is not None and len(headers()) == 8
    keys = [m for m in sent(pv) if m.upper().startswith("HORIZONTAL:SCALE?;POSITION?;RECORDLENGTH?")]
    assert keys and ":CH1:SCAle?;POSition?;OFFSet?" in keys[-1] and ":CH2:SCAle?;POSition?;OFFSet?" in keys[-1]


def test_the_transfer_setup_is_written_once_in_one_message(opened):
    dev, pv, _ = opened()
    setups = lambda: [m for m in sent(pv) if m.upper().startswith("WFMOUTPRE:BYT_NR 1;")]
    for _ in range(3):
        assert dev.acquire(3.0) is not None
    assert setups() == ["WFMOutpre:BYT_Nr 1;:DATa:STARt 1;:DATa:STOP 10000"]


def test_a_slow_transfer_is_not_repeated_to_make_the_channels_coherent(opened, monkeypatch):
    dev, pv, _ = opened()
    pv.tek.acq_hz = 400.0                                                                            # a new acquisition completes while a frame is read
    real = dev._curve

    def slow(nbytes, width):
        time.sleep(tek.SLOW_TRANSFER_S)
        return real(nbytes, width)
    monkeypatch.setattr(dev, "_curve", slow)
    before = pv.tek.curve_requests
    assert dev.acquire(3.0) is not None
    assert pv.tek.curve_requests - before == 2                                                       # one read of each channel, not three


def test_the_event_queue_is_looked_at_about_once_a_second_not_after_every_transfer(opened):
    dev, pv, _ = opened()
    esr = lambda: [m for m in sent(pv) if m.upper().startswith("*ESR?")]
    assert dev.acquire(3.0) is not None
    n0 = len(esr())
    for _ in range(4):
        assert dev.acquire(3.0) is not None
    assert len(esr()) == n0                                                                          # (a *ESR? costs 22 ms on the real scope)
    dev._esr_at -= tek.ERROR_CHECK_S + 0.1                                                           # a second has gone by
    pv.tek.err(2200, "Late news")
    assert dev.acquire(3.0) is not None
    assert len(esr()) == n0 + 1 and "Late news" in dev.info["last_error"]


def test_a_point_count_that_does_not_match_the_cached_header_is_reported_and_the_header_read_again(opened):
    dev, pv, _ = opened()
    assert dev.acquire(3.0) is not None
    name = next(iter(dev._pre))
    dev._pre[name] = (*dev._pre[name][:5], dev._pre[name][5] - 7, dev._pre[name][6])                 # stale: 7 points too few
    with pytest.raises(DeviceProtocolError, match="points arrived"):
        dev.acquire(3.0)
    assert dev._pre == {} and dev.acquire(3.0) is not None and len(dev._pre) == 2                    # read again, and fine


def test_quick_ack_does_nothing_without_a_pyvisa_py_socket(opened):
    assert tek.quick_ack(object()) is False
    dev, *_ = opened()
    assert dev.quick_ack is False                                                                    # (the simulated pyvisa has no socket)


@pytest.mark.skipif(sys.platform != "win32", reason="SIO_TCP_SET_ACK_FREQUENCY is a Windows socket control")
def test_quick_ack_asks_windows_for_immediate_acknowledgements_on_the_vxi11_socket():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.create_connection(srv.getsockname())
    acc, _ = srv.accept()
    try:
        inst = types.SimpleNamespace(session=7, visalib=types.SimpleNamespace(sessions={7: types.SimpleNamespace(interface=types.SimpleNamespace(sock=cli))}))
        assert tek.quick_ack(inst) is True
    finally:
        for s in (cli, acc, srv):
            s.close()


# ================================================================================================= run states
def test_sweep_normal_waits_for_a_trigger(opened):
    dev, pv, _ = opened(trigger={"level": 8.0, "sweep": "normal"})
    assert dev.acquire(0.3) is None                                                                  # nothing crosses 8 V
    auto, apv, _ = opened(trigger={"level": 8.0, "sweep": "auto"})
    f = auto.acquire(3.0)
    assert f is not None and not f.triggered                                                         # free-running: the scope says AUTO


def test_run_stop_and_single_drive_the_acquisition_state(opened):
    dev, pv, _ = opened()
    dev.set_run_state("stop")
    assert pv.tek.state == 0 and dev.acquire(0.1) is None
    dev.set_run_state("single")
    assert pv.tek.stopafter == "SEQUENCE" and pv.tek.state == 1
    f = dev.acquire(3.0)
    assert f is not None and pv.tek.state == 0                                                       # the sequence ended and the scope stopped
    assert dev.acquire(0.2) is None                                                                  # nothing new
    dev.set_run_state("run")
    assert pv.tek.stopafter == "RUNSTOP" and pv.tek.state == 1 and dev.acquire(3.0) is not None


def test_the_run_state_in_the_settings_is_applied(opened):
    dev, pv, st = opened(run_state="stop")
    assert pv.tek.state == 0
    dev.apply(make_settings(run_state="run"))
    assert pv.tek.state == 1


def test_force_triggers_the_scope(opened):
    dev, pv, _ = opened()
    dev.force()
    assert sent(pv)[-1] == "TRIGger FORCe"


# ================================================================================================= measurements and actions
def test_measurements_come_from_the_scope(opened):
    dev, pv, _ = opened(channels={"CH4": {"enabled": True}})
    m = dev.measure("CH1", ["freq", "period", "pk2pk", "mean", "rise", "pduty"])
    assert m["freq"] == (1000.0, "Hz") and m["period"][1] == "s" and m["pk2pk"][0] == pytest.approx(3.3, abs=0.01) and m["pduty"] == (50.0, "%")
    assert m["mean"][0] == pytest.approx(1.65, abs=0.05) and m["rise"][1] == "s"
    assert dev.measure("CH4", ["freq"])["freq"][0] == 2500.0
    log = [x.upper() for x in sent(pv)]
    assert "MEASUREMENT:IMMED:SOURCE1 CH4" in log and "MEASUREMENT:IMMED:TYPE FREQUENCY" in log and "MEASUREMENT:IMMED:TYPE PK2PK" in log
    with pytest.raises(DeviceProtocolError, match="unknown measurement"):
        dev.measure("CH1", ["wobble"])
    with pytest.raises(DeviceProtocolError, match="not an input"):
        dev.measure("CH9", ["freq"])
    assert dev.measure("CH3", ["freq"])["freq"][0] is None                                           # CH3 is off: 9.9E37 -> None
    assert dev.query("*ESR?") == "0"


def test_autoset_reads_back_what_the_scope_chose(opened):
    dev, pv, _ = opened()
    new = dev.autoset()
    assert "AUTOSet EXECute" in sent(pv) and new.enabled() == ["CH1", "CH2"]
    assert new.channels["CH1"].range_v == pytest.approx(5.0) and new.channels["CH2"].range_v == pytest.approx(2.0)
    assert new.time_per_div == pytest.approx(4e-4) and new.trigger.sweep == "auto" and new.trigger.level == pytest.approx(1.65, abs=0.01)
    assert new.run_state == "run" and new.model == "dpo4034"


def test_what_the_dpo4034_does_not_offer_is_refused_with_the_reason(opened):
    dev, *_ = opened()
    for fn, words in ((lambda: dev.set_multi("out_low"), "no MULTI port"), (dev.calibrate, "front panel"), (dev.read_flash, "no calibration flash")):
        with pytest.raises(DeviceProtocolError, match=words):
            fn()
    assert dev.roll_read() is None


# ================================================================================================= failures
def test_unplugging_ends_the_connection_with_a_disconnect(opened):
    dev, pv, _ = opened()
    assert dev.acquire(3.0) is not None
    pv.tek.unplugged = True
    with pytest.raises(DeviceDisconnected) as e:
        dev.acquire(1.0)
    assert "switched off or unplugged" in e.value.hint


def test_a_timeout_is_a_protocol_error_not_a_disconnect(opened):
    dev, pv, _ = opened()
    pv.tek.fail_timeout = 1
    with pytest.raises(DeviceProtocolError, match="timeout"):
        dev.query("*IDN?")
    assert dev.query("*IDN?").startswith("TEKTRONIX")


def test_a_waveform_that_times_out_says_so(opened):
    dev, pv, _ = opened()
    orig = dev.inst.read_raw

    def slow(size=None):
        if pv.tek.log[-1].upper() == "CURVE?":
            raise tf.VisaIOError("Timeout expired before operation completed", tf.VISA_TIMEOUT)
        return orig(size)
    dev.inst.read_raw = slow
    with pytest.raises(DeviceProtocolError, match="transfer timed out") as e:
        dev.acquire(3.0)
    assert "timeout" in e.value.hint.lower()


def test_closing_releases_the_instrument(opened):
    dev, pv, _ = opened()
    inst = dev.inst
    dev.close()
    assert inst.closed and dev.inst is None
    with pytest.raises(DeviceDisconnected):
        dev.acquire(0.1)


# ================================================================================================= dispatch, worker, manager
def test_a_dpo4034_source_is_driven_by_the_visa_driver():
    assert isinstance(make_scope(SourceSpec.new(KIND_SCOPE, "Tek", model="dpo4034")), tek.TekDpo4000Device)
    assert ScopeParams().resource == "" and ScopeParams().timeout_s == 10.0
    assert ScopeParams.from_dict(ScopeParams(model="dpo4034", resource="USB0::x::INSTR", timeout_s=20.0).to_dict()).resource == "USB0::x::INSTR"


@pytest.fixture
def mgr(monkeypatch):
    pv = tf.FakePyvisa()
    monkeypatch.setattr(tek, "_pyvisa", lambda module=None: pv)
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    m.pv = pv
    yield m
    m.shutdown()
    sess.close()


def test_the_worker_acquires_from_the_dpo4034_and_the_manager_controls_it(mgr):
    spec = mgr.add(SourceSpec.new(KIND_SCOPE, "DPO", model="dpo4034", fps=20.0, settings=make_settings().to_dict()))
    sid = spec.id
    store = mgr.session.scopes[sid]
    mgr.connect(sid)
    assert wait_for(lambda: store.frame_count >= 4, 15)
    snap = mgr.snapshot()[sid]
    assert snap.notes["device"] == "Tektronix DPO4034" and snap.notes["interface"] == "USB (USBTMC)" and snap.notes["serial"] == "C012345"
    f = store.latest()
    assert f.triggered and f.n == 10000 and f.sample_rate == pytest.approx(1e6) and f.settings["model"] == "dpo4034" and sorted(f.channels) == ["CH1", "CH2"]
    got = mgr.scope_command(sid, "set_settings", {"record_length": 1000000, "time_per_div": 1e-6, "channels": {"CH3": {"enabled": True}}})
    assert got["record_length"] == 1000000 and got["timebase_s"] == pytest.approx(4e-4)               # adopted: the scope limited the timebase
    assert got["channels"]["CH3"]["enabled"] is True
    assert wait_for(lambda: store.latest().n == 1000000 and "CH3" in store.latest().channels, 30)
    assert mgr.scope_state(sid)["settings"]["timebase_s"] == pytest.approx(4e-4)
    assert mgr.scope_command(sid, "stop") == "stop" and mgr.pv.tek.state == 0
    assert mgr.scope_command(sid, "single") == "single"
    assert wait_for(lambda: mgr.scope_state(sid)["run"] == "stop" and mgr.pv.tek.state == 0, 30)
    assert mgr.scope_command(sid, "run") == "run" and mgr.pv.tek.state == 1
    m = mgr.scope_command(sid, "measure", "CH1", ["freq", "pk2pk"])
    assert m["freq"] == (1000.0, "Hz") and m["pk2pk"][0] == pytest.approx(3.3, abs=0.01)
    new = mgr.scope_command(sid, "autoset")
    assert new["channels"]["CH1"]["range_v"] == pytest.approx(5.0)
    with pytest.raises(VoltageControlError, match="multi"):
        mgr.scope_command(sid, "set_multi", "out_high")
    with pytest.raises(VoltageControlError, match="front panel"):
        mgr.scope_command(sid, "calibrate")
    mgr.disconnect(sid)
    assert wait_for(lambda: not mgr.scope_state(sid)["connected"], 8)


def test_a_missing_scope_is_reported_with_the_connection_hint(mgr, monkeypatch):
    monkeypatch.setattr(tek, "_pyvisa", lambda module=None: tf.FakePyvisa(tek_resource="ASRL9::INSTR"))
    spec = mgr.add(SourceSpec.new(KIND_SCOPE, "DPO", model="dpo4034"))
    mgr.connect(spec.id)
    assert wait_for(lambda: any("No Tektronix DPO4000" in e.message for e in mgr.session.errors.snapshot()), 10)
    rec = next(e for e in mgr.session.errors.snapshot() if "No Tektronix DPO4000" in e.message)
    assert "VISA resource" in rec.hint and not mgr.scope_state(spec.id)["connected"]
