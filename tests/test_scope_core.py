"""Oscilloscope core: settings, the simulated VDS1022, the ``vds1022`` package wrapper against a stand-in module, the worker and
manager end to end, the frame store and recording, and the measurements / math / FFT / decoders against synthetic signals with
analytically known answers. No real scope was available: the package calls are those of its public API (see devices/scope.py)."""
import math
import shutil
import sys
import threading
import time
import types
from array import array

import numpy as np
import pytest

from app.analysis import scope_measure as sm
from app.core.clock import SessionClock
from app.core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError, VoltageControlError
from app.devices.manager import SCOPE_COMMANDS, SourceManager
from app.devices.assets import default_firmware
from app.devices.scope import (DRIVER_HINT, FIRMWARE_HINT, INSTALL_HINT, ScopeFrame, SimScope, Vds1022Device, apply_invert,
                               make_scope, mid_level)
from app.devices.specs import (INSTRUMENT_KINDS, KIND_LABELS, KIND_SCOPE, POWER_KINDS, SCOPE_KINDS, SCOPE_MODELS, SCOPE_TIME_PER_DIV,
                               ScopeParams, ScopeSettings, SourceSpec, next_color, scope_rate, scope_ranges, snap_scope_range)
from app.storage.recording import Recorder, open_recording
from app.storage.scope_store import FrameFile, ScopeStore, ScopeWriter, export_frame_csv, open_scope_store
from app.storage.session import Session

from test_acquisition import wait_for


# ================================================================================================= specs and settings
def test_the_scope_kind_and_its_parameters():
    spec = SourceSpec.new(KIND_SCOPE, "Scope", simulated=True)
    assert KIND_LABELS[KIND_SCOPE] == "Oscilloscope" and spec.is_scope and not spec.is_instrument
    assert KIND_SCOPE in SCOPE_KINDS and KIND_SCOPE not in INSTRUMENT_KINDS + POWER_KINDS and next_color(KIND_SCOPE, ())
    p = spec.scope()
    assert (p.model, p.firmware, p.fps, p.record_frames, p.record_fps, p.stall_timeout_s, p.run_on_connect) == \
        ("vds1022", "", 10.0, True, 5.0, 5.0, True)
    assert p.label == "OWON VDS1022" and p.max_input_v == 40.0
    assert ScopeParams(model="vds1022i").max_input_v == 400.0 and SCOPE_MODELS["vds1022i"]["isolated"]
    assert ScopeParams.from_dict(p.to_dict()) == p and isinstance(make_scope(spec), SimScope)
    assert isinstance(make_scope(SourceSpec.new(KIND_SCOPE, "Real", firmware="x", link="package")), Vds1022Device)


def test_settings_snap_to_the_hardware_and_round_trip():
    s = ScopeSettings()
    assert s.enabled() == ["CH1", "CH2"] and s.sample_rate == 1e6 and s.time_per_div == 5e-4 and not s.roll_active
    assert ScopeSettings.from_dict(s.to_dict()) == s
    assert scope_rate(7e6) == 100e6 / 14 and scope_rate(1e9) == 100e6 and scope_rate(1.0) == 100e6 / round(100e6 / 2.5)
    assert scope_ranges(10)[0] == 0.5 and scope_ranges(1)[-1] == 50.0 and snap_scope_range(3.0, 10) == 5.0
    assert snap_scope_range(900, 10) == 500.0
    assert SCOPE_TIME_PER_DIV[0] == 5e-6 and SCOPE_TIME_PER_DIV[-1] == 200.0 and 1e-3 in SCOPE_TIME_PER_DIV
    n = s.merge({"channels": {"CH1": {"range_v": 3.0, "probe": 9}}, "trigger": {"level": 100.0}, "time_per_div": 1e-3})
    c1 = n.channels["CH1"]
    assert c1.probe == 10.0 and c1.range_v == 5.0 and n.timebase_s == 1e-2
    lo, hi = c1.ylim()
    assert (lo, hi) == (-1.5, 3.5) and n.trigger.level == pytest.approx(hi - 5.0 * 10 / 250)       # kept on the screen
    assert n.merge({"sample_rate": 2000}).roll_active and n.merge({"timebase_s": 2.0, "roll": "off"}).roll_active is False
    assert n.merge({"roll": "on"}).roll_active
    ext = n.merge({"trigger": {"source": "EXT"}})
    assert ext.multi == "trigger_in" and ext.merge({"trigger": {"source": "CH1"}}).multi == "trigger_out"
    assert s.merge({"multi": "out_high"}).multi == "out_high"
    assert ScopeSettings.from_dict({"channels": {"CH1": {"coupling": "XX"}}, "trigger": {"sweep": "?"}}).normalised() \
        .channels["CH1"].coupling == "DC"


@pytest.mark.parametrize("changes, words", [
    ({"channels": {"CH1": {"enabled": False}, "CH2": {"enabled": False}}}, "at least one channel"),
    ({"channels": {"CH1": {"coupling": "RF"}}}, "unknown coupling"),
    ({"trigger": {"source": "EXT", "mode": "pulse"}}, "edges only"),
    ({"trigger": {"source": "EXT"}, "multi": "out_high"}, "trigger input"),
    ({"channels": {"CH1": {"enabled": False}}}, "trigger source CH1 is switched off"),
    ({"timebase_s": 1e-6}, "frame duration"),
    ({"trigger": {"position": 1.5}}, "trigger position"),
    ({"run_state": "go"}, "unknown run_state"),
    ({"bogus": 1}, "unknown scope setting"),
    ({"channels": {"CH3": {}}}, "channels.CH3"),
])
def test_impossible_settings_are_refused_with_the_reason(changes, words):
    with pytest.raises(ValueError, match=words):
        ScopeSettings().merge(changes)


# ================================================================================================= the simulated scope
@pytest.fixture
def sim():
    s = SimScope(seed=4, clock=SessionClock())
    s.open()
    s.apply(ScopeSettings().normalised())
    yield s
    s.close()


def apply(sim, **changes):
    s = sim.settings.merge(changes)
    sim.apply(s)
    return s


def trig_time(frame):
    return frame.t_ns / 1e9


def test_an_edge_trigger_puts_the_crossing_at_the_trigger_position(sim):
    for cond, position in (("rise", 0.5), ("fall", 0.1), ("rise", 0.9)):
        s = apply(sim, trigger={"condition": cond, "position": position, "level": 1.5, "sweep": "normal"})
        f = sim.acquire(1.0)
        assert f is not None and f.triggered and f.n == 5000 and f.trigger_index == round(position * 5000)
        assert f.sample_rate == s.sample_rate == 1e6 and set(f.channels) == {"CH1", "CH2"}
        t, dt = trig_time(f), 1 / f.sample_rate
        before, after = sim.signal("CH1", np.array([t - 1.5 * dt]))[0], sim.signal("CH1", np.array([t + 0.4 * dt]))[0]
        assert (before < 1.5 <= after) if cond == "rise" else (before > 1.5 >= after)
        y = f.channels["CH1"]
        i = f.trigger_index
        assert (y[i - 3] < 1.5 < y[i + 3]) if cond == "rise" else (y[i - 3] > 1.5 > y[i + 3])


def test_pulse_and_slope_triggers_check_the_width(sim):
    apply(sim, trigger={"mode": "pulse", "condition": "rise", "compare": ">", "width_s": 0.4e-3, "level": 1.5, "sweep": "normal"})
    f = sim.acquire(1.0)
    t = trig_time(f)
    assert f.triggered and sim.signal("CH1", np.array([t - 20e-6]))[0] > 3.0 and sim.signal("CH1", np.array([t + 5e-6]))[0] < 1.5
    apply(sim, trigger={"mode": "pulse", "compare": "=", "width_s": 0.5e-3, "level": 1.5, "sweep": "normal"})
    assert sim.acquire(1.0).triggered
    apply(sim, trigger={"mode": "pulse", "compare": "<", "width_s": 0.4e-3, "level": 1.5, "sweep": "normal"})
    assert sim.acquire(0.3) is None                                   # every positive pulse is 0.5 ms long
    # CH2: 0.9 V sine at 1 kHz; from -0.5 V to +0.5 V it takes 2 asin(0.5 / 0.9) / (2 pi 1 kHz) = 187.5 us
    apply(sim, trigger={"source": "CH2", "mode": "slope", "condition": "rise", "compare": "<", "width_s": 250e-6, "level": 0.5,
                        "level_low": -0.5, "sweep": "normal"})
    f = sim.acquire(1.0)
    t = trig_time(f)
    assert f.triggered and sim.signal("CH2", np.array([t - 2e-6]))[0] < 0.5 <= sim.signal("CH2", np.array([t + 0.5e-6]))[0]
    apply(sim, trigger={"source": "CH2", "mode": "slope", "compare": ">", "width_s": 250e-6, "level": 0.5, "level_low": -0.5,
                        "sweep": "normal"})
    assert sim.acquire(0.3) is None


def test_the_ext_input_triggers_on_the_ttl_edges(sim):
    s = apply(sim, trigger={"source": "EXT", "condition": "rise", "sweep": "normal"})
    assert s.multi == "trigger_in"
    f = sim.acquire(1.0)
    t = trig_time(f)
    assert f.triggered and sim.signal("CH1", np.array([t - 30e-6]))[0] < 0.3 and sim.signal("CH1", np.array([t + 30e-6]))[0] > 3.0


def test_sweep_auto_runs_free_normal_waits_once_stops_and_force_triggers(sim):
    apply(sim, trigger={"level": 6.0, "sweep": "auto"})                # above the 3.3 V square wave: never triggers
    f = sim.acquire(1.0)
    assert f is not None and not f.triggered
    apply(sim, trigger={"level": 6.0, "sweep": "normal"})
    t0 = time.perf_counter()
    assert sim.acquire(0.2) is None and time.perf_counter() - t0 >= 0.18
    sim.force()
    f = sim.acquire(1.0)
    assert f is not None and not f.triggered
    apply(sim, trigger={"level": 1.5, "sweep": "once"})
    assert sim.acquire(1.0).triggered and sim.acquire(0.1) is None
    apply(sim, trigger={"level": 1.5, "sweep": "once"})                # applying the settings re-arms it
    assert sim.acquire(1.0) is not None


def test_holdoff_spaces_the_triggers(sim):
    apply(sim, timebase_s=100e-6, trigger={"holdoff_s": 3.5e-3, "sweep": "normal"})
    times = [sim.acquire(1.0).t_ns for _ in range(5)]
    assert min(np.diff(times)) >= 3.5e6


def test_coupling_probe_range_quantisation_clipping_and_peak_detect(sim):
    f = sim.acquire(1.0)
    assert abs(float(f.channels["CH1"].mean()) - 1.65) < 0.1 and not any(f.clipped.values())
    y2 = f.channels["CH2"]
    step = 5.0 / 250                                                   # CH2: 5 V over 250 ADC steps
    assert np.allclose(y2 / step, np.round(y2 / step), atol=1e-3) and abs(float(y2.max()) - 0.9) < 0.05
    apply(sim, channels={"CH1": {"coupling": "AC"}, "CH2": {"coupling": "GND"}})
    f = sim.acquire(1.0)
    assert abs(float(f.channels["CH1"].mean())) < 0.1 and float(np.abs(f.channels["CH2"]).max()) <= step + 1e-6
    apply(sim, channels={"CH1": {"coupling": "DC", "probe": 1, "range_v": 0.5, "offset": 0.5}})
    f = sim.acquire(1.0)
    assert f.clipped["CH1"] and float(f.channels["CH1"].max()) == pytest.approx(0.25, abs=1e-6)
    apply(sim, peak=True, channels={"CH1": {"probe": 10, "range_v": 10}})
    f = sim.acquire(1.0)
    y = f.channels["CH1"]
    assert f.peak and np.all(y[0::2] <= y[1::2])


def test_roll_mode_returns_continuous_chunks(sim):
    s = apply(sim, timebase_s=5.0)
    assert s.roll_active and s.sample_rate == 1000.0 and sim.acquire(0.05) is None
    time.sleep(0.25)
    a = sim.roll_read()
    time.sleep(0.1)
    b = sim.roll_read()
    assert a.roll and b.roll and not a.triggered and a.trigger_index == 0 and 150 < a.n < 600
    assert abs(b.t0_ns - a.t_end_ns) <= 1


def test_autoset_finds_ranges_timebase_and_level(sim):
    apply(sim, channels={"CH1": {"range_v": 500.0}, "CH2": {"enabled": False}}, timebase_s=1.0)
    s = sim.autoset()
    assert s.enabled() == ["CH1", "CH2"] and s.channels["CH1"].range_v == 5.0 and s.channels["CH2"].range_v == 5.0
    assert s.timebase_s == 5e-3 and abs(s.trigger.level - 1.65) < 0.2 and s.trigger.sweep == "auto"
    assert sim.settings == s and ("autoset",) in sim.calls


def test_frame_helpers():
    f = ScopeFrame(t_ns=10_000_000, sample_rate=1e6, trigger_index=100, channels={"CH1": np.arange(400, dtype=np.float32),
                                                                                     "CH2": np.ones(400, np.float32)})
    assert f.n == 400 and f.t0_ns == 9_900_000 and f.t_end_ns == 10_300_000 and f.times_s()[100] == 0.0
    assert f.index_at(-1.0) == 0 and f.index_at(50e-6) == 150 and f.nbytes == 3200 and mid_level(f, "CH1") == 199.5
    s = ScopeSettings().merge({"channels": {"CH2": {"invert": True}}})
    apply_invert(f, s)
    assert f.channels["CH2"][0] == -1.0 and f.channels["CH1"][5] == 5.0


# ================================================================================================= the vds1022 package wrapper
class FakeFrame:
    def __init__(self, channel, y, rate, offset):
        self.channel = channel
        self._y = np.asarray(y, dtype=np.float32)
        self.sx = 1 / rate
        self.tx = offset / rate

    @property
    def name(self):
        return "CH" + str(self.channel + 1)

    @property
    def xlim(self):
        return self.tx, self.tx + self.sx * len(self._y)

    def x(self):
        return np.linspace(self.tx, self.tx + self.sx * len(self._y), len(self._y), dtype=np.float32)

    def y(self):
        return self._y

    def clipped(self):
        return bool(np.abs(self._y).max() >= 5.0)


class FakeFrames(tuple):
    def __new__(cls, frames, clock):
        return tuple.__new__(cls, frames)

    def __init__(self, frames, clock):
        self.clock = clock

    def __iter__(self):
        return (f for f in tuple.__iter__(self) if f)


def fake_vds_module(fail=None):
    """A stand-in for the ``vds1022`` package: the public calls the wrapper uses, recording what it is asked."""
    m = types.ModuleType("vds1022")
    m.CH1, m.CH2, m.EXT = 0, 1, 2
    m.AC, m.DC, m.GND = 0, 1, 2
    m.EDGE, m.SLOPE, m.PULSE = 0, 2, 3
    m.RISE_SUP, m.RISE_EQU, m.RISE_INF = 0, 1, 2
    m.FALL_SUP, m.FALL_EQU, m.FALL_INF = 3 - 128, 4 - 128, 5 - 128
    m.RISE, m.FALL = m.RISE_SUP, m.FALL_SUP
    m.AUTO, m.NORMAL, m.ONCE = 0, 1, 2
    m.VOLT_RANGES = (50e-3, 100e-3, 200e-3, 500e-3, 1, 2, 5, 10, 20, 50)
    m.log = []
    m.instances = []

    class VDS1022:
        def __init__(self, firmware=None, flash=None, debug=False):
            m.log.append(("init", firmware))
            if fail is not None:
                raise fail
            self.on, self.probe, self.voltrange, self.voltoffset = [False, False], [10, 10], [2, 2], [0, 0]
            self.sampling_rate, self.sweepmode, self.trigger_position = 250e3, None, 0.5
            self.serial, self.version, self.vfpga = "VDS1022I1809215", "V2.7.0", 3
            self.block = False
            self._stop = threading.Event()
            m.instances.append(self)

        def set_channel(self, channel, range=20, offset=0.5, probe=10, coupling=1):
            m.log.append(("set_channel", channel, range, offset, probe, coupling))
            self.on[channel] = True
            self.probe[channel], self.voltrange[channel], self.voltoffset[channel] = probe, range / probe, offset - 0.5

        def set_sampling(self, rate, roll=None, peak=False):
            m.log.append(("set_sampling", rate, roll, peak))
            self.sampling_rate = 100e6 / max(1, round(100e6 / max(3, rate)))

        def set_trigger(self, source, mode=0, condition=0, position=0.5, level=0, width=30e-9, holdoff=100e-9, sweep=2):
            m.log.append(("set_trigger", dict(source=source, mode=mode, condition=condition, position=position, level=level,
                                              width=width, holdoff=holdoff, sweep=sweep)))
            self.sweepmode, self.trigger_position = sweep, position

        def set_multi(self, state):
            m.log.append(("set_multi", state))

        def _frames(self, n, offset):
            t = (np.arange(n) + offset) / self.sampling_rate
            ys = [2.0 * np.sin(2 * np.pi * 1000 * t), 0.5 + 0 * t]
            return FakeFrames([FakeFrame(c, ys[c], self.sampling_rate, offset) if self.on[c] else None for c in (0, 1)],
                              time.perf_counter())

        def fetch(self, autorange=False):
            m.log.append(("fetch",))
            if self.block:                               # NORMAL sweep without a trigger: the package waits until stop()
                self._stop.wait()
                self._stop.clear()
                raise StopIteration
            return self._frames(5000, -round(5000 * self.trigger_position))

        def read_iter(self):
            m.log.append(("read_iter",))
            off = 0
            while True:
                time.sleep(0.02)
                yield self._frames(20, off)
                off += 20

        def get_triggered(self):
            return 1

        def force_trigger(self):
            m.log.append(("force_trigger",))

        def autoset(self):
            m.log.append(("autoset",))
            self.on = [True, True]
            self.voltrange, self.probe, self.voltoffset, self.sampling_rate = [1, 0.5], [10, 10], [-0.2, 0.0], 1e6

        def calibrate(self):
            m.log.append(("calibrate",))

        def read_flash(self):
            m.log.append(("read_flash",))
            return array("B", bytes(range(256)) * 7 + bytes(210))

        def write_flash(self, source):
            m.log.append(("write_flash",))

        def sync_flash(self):
            m.log.append(("sync_flash",))

        def stop(self):
            m.log.append(("stop",))
            self._stop.set()
            return True

        def dispose(self):
            m.log.append(("dispose",))

    m.VDS1022 = VDS1022
    return m


@pytest.fixture
def vds():
    m = fake_vds_module()
    dev = Vds1022Device(ScopeParams(model="vds1022i", firmware=""), clock=SessionClock(), module=m)
    dev.open()
    yield dev, m
    dev.close()
    assert not any(e[0] in ("write_flash", "sync_flash") for e in m.log)           # the flash is never written


def test_the_wrapper_opens_the_package_scope_and_maps_the_settings(vds):
    dev, m = vds
    assert m.log[0] == ("init", default_firmware("owon")) and dev.info["device"] == "OWON VDS1022I" and dev.info["serial"] == "VDS1022I1809215"
    assert "warning" not in dev.info
    s = ScopeSettings().merge({"channels": {"CH2": {"enabled": False}},
                               "trigger": {"mode": "pulse", "condition": "fall", "compare": "<", "level": 1.0, "width_s": 2e-3,
                                           "holdoff_s": 1e-6, "position": 0.25, "sweep": "normal"}, "multi": "out_high"})
    m.log.clear()
    dev.apply(s)
    calls = [e[0] for e in m.log]
    assert calls == ["set_channel", "set_sampling", "set_trigger", "set_multi"]
    assert m.log[0] == ("set_channel", 0, 10.0, 0.3, 10.0, m.DC) and m.instances[0].on == [True, False]
    assert m.log[1] == ("set_sampling", 1e6, False, False)
    assert m.log[2][1] == dict(source=m.CH1, mode=m.PULSE, condition=m.FALL_INF, position=0.25, level=1.0, width=2e-3, holdoff=1e-6,
                               sweep=m.NORMAL)
    assert m.log[3] == ("set_multi", 1) and dev.sample_rate == 1e6
    m.log.clear()
    dev.apply(s.merge({"channels": {"CH2": {"enabled": True, "coupling": "AC"}}, "multi": "trigger_out",
                       "trigger": {"source": "CH2", "mode": "slope", "condition": "rise", "compare": "=", "level": 0.8,
                                   "level_low": -0.4}}))
    trig = [e for e in m.log if e[0] == "set_trigger"][0][1]
    assert trig["mode"] == m.SLOPE and trig["condition"] == m.RISE_EQU and trig["level"] == (0.8, -0.4) and trig["source"] == m.CH2
    assert ("set_channel", 1, 5.0, 0.5, 10.0, m.AC) in m.log and not any(e[0] == "set_multi" for e in m.log)
    m.log.clear()
    dev.apply(s.merge({"trigger": {"source": "EXT", "mode": "edge"}, "multi": "trigger_out", "timebase_s": 10.0, "peak": True}))
    trig = [e for e in m.log if e[0] == "set_trigger"][0][1]
    assert trig["source"] == m.EXT and trig["condition"] == m.FALL and ("set_sampling", 500.0, True, True) in m.log


def test_the_wrapper_converts_frames_to_session_time(vds):
    dev, m = vds
    dev.apply(ScopeSettings().merge({"trigger": {"position": 0.2}}))
    f = dev.acquire(1.0)
    assert f.n == 5000 and f.trigger_index == 1000 and f.triggered and f.sample_rate == 1e6 and not f.roll
    assert abs(f.t_end_ns - dev.clock.now()) < 50e6                                # ends when it was read
    x = (np.arange(5000) - 1000) / 1e6
    assert np.allclose(f.channels["CH1"], 2.0 * np.sin(2 * np.pi * 1000 * x), atol=1e-4) and np.all(f.channels["CH2"] == 0.5)


def test_a_frame_that_does_not_come_is_given_up_and_the_settings_are_sent_again(vds):
    dev, m = vds
    dev.apply(ScopeSettings().merge({"trigger": {"sweep": "normal"}}))
    m.instances[0].block = True
    t0 = time.perf_counter()
    assert dev.acquire(0.1) is None and 0.1 <= time.perf_counter() - t0 < 1.0 and ("stop",) in m.log
    m.instances[0].block = False
    m.log.clear()
    assert dev.acquire(1.0) is not None and [e[0] for e in m.log][:2] == ["set_channel", "set_channel"]


def test_the_wrapper_roll_mode_force_autoset_calibrate_and_flash(vds):
    dev, m = vds
    dev.apply(ScopeSettings().merge({"timebase_s": 5.0}))
    a, b = dev.roll_read(), dev.roll_read()
    assert a.roll and a.n == 20 and abs(b.t0_ns - a.t_end_ns) <= 1 and ("read_iter",) in m.log
    dev.force()
    assert ("force_trigger",) in m.log
    s = dev.autoset()
    assert s.channels["CH1"].range_v == 10.0 and s.channels["CH1"].offset == pytest.approx(0.3) and s.channels["CH2"].range_v == 5.0
    assert s.timebase_s == 5e-3 and s.trigger.source == "CH1" and abs(s.trigger.level) < 0.1 and not s.roll_active
    m.log.clear()
    dev.calibrate()
    assert m.log[0] == ("calibrate",) and ("set_channel", 0, 10.0, 0.3, 10.0, m.DC) in m.log
    data = dev.read_flash()
    assert isinstance(data, bytes) and len(data) == 2002 and data[:3] == b"\x00\x01\x02"


def test_the_wrapper_explains_what_is_missing(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "vds1022", None)
    with pytest.raises(DeviceOpenError) as e:
        Vds1022Device(ScopeParams()).open()
    assert e.value.hint == INSTALL_HINT and "pip install" in e.value.hint
    for exc, hint, words in ((Exception("USB device 5345:1234 not found or locked by another application."), DRIVER_HINT, "No OWON"),
                             (AssertionError("Firmware not found at C:/x/VDS1022_FPGAV3_*.bin"), FIRMWARE_HINT, "firmware"),
                             (AttributeError("'NoneType' object has no attribute 'enumerate_devices'"), DRIVER_HINT, "libusb")):
        with pytest.raises(DeviceOpenError, match=words) as e:
            Vds1022Device(ScopeParams(), module=fake_vds_module(fail=exc)).open()
        assert e.value.hint == hint
    assert "Zadig" in DRIVER_HINT and "OWON_VDS_C2_Setup" in FIRMWARE_HINT
    with pytest.raises(DeviceOpenError) as e:
        Vds1022Device(ScopeParams(firmware=str(tmp_path / "missing.bin")), module=fake_vds_module()).open()
    assert e.value.hint == FIRMWARE_HINT
    fw = tmp_path / "VDS1022_FPGAV3_test.bin"
    fw.write_bytes(b"x")
    m = fake_vds_module()
    a = Vds1022Device(ScopeParams(firmware=str(fw)), module=m)
    a.open()
    assert m.log[0] == ("init", str(fw)) and "is a VDS1022I" in a.info["warning"]
    with pytest.raises(DeviceOpenError, match="one scope per program"):
        Vds1022Device(ScopeParams(), module=fake_vds_module()).open()
    a.close()
    b = Vds1022Device(ScopeParams(), module=fake_vds_module())
    b.open()
    b.close()
    with pytest.raises(DeviceDisconnected):
        b.acquire(0.1)


# ================================================================================================= worker and manager
@pytest.fixture
def mgr():
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def sim_spec(**kw):
    kw.setdefault("fps", 20.0)
    return SourceSpec.new(KIND_SCOPE, "Scope", simulated=True, **kw)


def test_the_worker_acquires_and_the_manager_controls_run_stop_single(mgr):
    spec = mgr.add(sim_spec())
    sid = spec.id
    store = mgr.session.scopes[sid]
    assert mgr.session.scope_ids() == [sid] and mgr.scope_state(sid)["connected"] is False
    with pytest.raises(VoltageControlError, match="not connected"):
        mgr.scope_command(sid, "run")
    mgr.connect(sid)
    assert wait_for(lambda: store.frame_count >= 5, 6)
    st = mgr.scope_state(sid)
    assert set(st) == {"run", "settings", "triggered", "status", "fps", "sample_rate", "roll", "frames", "seq", "busy", "connected"}
    assert st["run"] == "run" and st["connected"] and st["sample_rate"] == 1e6 and not st["roll"]
    assert wait_for(lambda: mgr.scope_state(sid)["fps"] > 5 and mgr.scope_state(sid)["status"] == "trig'd", 4)
    snap = mgr.snapshot()[sid]
    assert snap.notes["device"] == "Simulated OWON VDS1022" and snap.rate_hz > 5
    f = store.latest()
    assert f.triggered and f.settings["timebase_s"] == 5e-3 and f.seq > 0
    assert mgr.scope_command(sid, "stop") == "stop"
    time.sleep(0.15)
    n = store.frame_count
    time.sleep(0.3)
    assert store.frame_count == n and mgr.scope_state(sid)["status"] == "stop"
    assert mgr.scope_command(sid, "single") == "single"
    assert wait_for(lambda: mgr.scope_state(sid)["run"] == "stop", 3) and store.frames_total == n + 1
    mgr.scope_command(sid, "run")
    assert wait_for(lambda: store.frames_total > n + 3, 3)
    labels = [e.label for e in mgr.session.events.all()]
    assert labels == ["Stop", "Single", "Run"] and spec.params["settings"]["run_state"] == "run"
    assert set(SCOPE_COMMANDS) == {"set_settings", "run", "stop", "single", "force", "autoset", "calibrate", "set_multi", "read_flash", "measure"}


def test_settings_change_through_the_manager_and_are_saved_in_the_spec(mgr):
    spec = mgr.add(sim_spec())
    sid = spec.id
    got = mgr.scope_command(sid, "set_settings", {"channels": {"CH1": {"range_v": 20.0}}})        # offline: saved for connect
    assert got["channels"]["CH1"]["range_v"] == 20.0 and spec.params["settings"]["channels"]["CH1"]["range_v"] == 20.0
    mgr.connect(sid)
    store = mgr.session.scopes[sid]
    assert wait_for(lambda: store.frame_count > 0, 6) and store.latest().settings["channels"]["CH1"]["range_v"] == 20.0
    got = mgr.scope_command(sid, "set_settings", {"time_per_div": 1e-4, "channels": {"CH2": {"invert": True}}})
    assert got["timebase_s"] == 1e-3 and spec.params["settings"]["timebase_s"] == 1e-3
    assert wait_for(lambda: store.latest().sample_rate == 5e6, 3)
    f = store.latest()
    assert f.settings["channels"]["CH2"]["invert"] and abs(float(f.channels["CH2"].max()) - 0.9) < 0.05     # an inverted sine
    with pytest.raises(VoltageControlError, match="at least one channel"):
        mgr.scope_command(sid, "set_settings", {"channels": {"CH1": {"enabled": False}, "CH2": {"enabled": False}}})
    with pytest.raises(VoltageControlError, match="Unknown oscilloscope command"):
        mgr.scope_command(sid, "write_flash", b"")
    with pytest.raises(VoltageControlError, match="not an oscilloscope"):
        mgr.scope_command("nope", "run")
    assert [e.label for e in mgr.session.events.all()] == []                     # setting changes are not events


def test_force_autoset_calibrate_multi_flash_and_roll_through_the_manager(mgr):
    spec = mgr.add(sim_spec())
    sid = spec.id
    store = mgr.session.scopes[sid]
    mgr.connect(sid)
    assert wait_for(lambda: store.frame_count > 0, 6)
    mgr.scope_command(sid, "set_settings", {"trigger": {"level": 6.0, "sweep": "normal"}})
    assert wait_for(lambda: mgr.scope_state(sid)["status"] == "wait", 3)
    n = store.frames_total
    mgr.scope_command(sid, "force")
    assert wait_for(lambda: store.frames_total > n, 3) and not store.latest().triggered
    s = mgr.scope_command(sid, "autoset")
    assert s["trigger"]["sweep"] == "auto" and abs(s["trigger"]["level"] - 1.65) < 0.2
    assert wait_for(lambda: mgr.scope_state(sid)["status"] == "trig'd", 3)
    assert mgr.scope_command(sid, "calibrate") is True
    assert mgr.scope_command(sid, "set_multi", "out_high") == "out_high" and mgr.workers[sid].transport.multi_state == "out_high"
    data = mgr.scope_command(sid, "read_flash")
    assert isinstance(data, bytes) and len(data) == 2002
    labels = [e.label for e in mgr.session.events.all()]
    assert labels == ["Autoset", "Calibrated", "MULTI high"]
    mgr.scope_command(sid, "set_settings", {"timebase_s": 5.0, "peak": True})       # 1 kSa/s: peak detect shows the 1 kHz signal
    assert wait_for(lambda: store.roll_samples > 200, 4) and mgr.scope_state(sid)["status"] == "roll"
    r = store.roll_range()
    t, mean, lo, hi = store.roll_window(r[0], r[1], "CH1", max_points=50)
    assert len(t) == 50 and np.all(lo <= hi) and np.nanmax(hi) > 3.0 and np.nanmin(lo) < 0.3
    t_all, v_all = store.roll_rows(r[0], r[1], "CH2")
    assert np.all(np.diff(t_all) > 0) and len(v_all) == store.roll_samples


def test_a_failing_scope_reconnects_after_three_failed_acquisitions(mgr):
    spec = mgr.add(sim_spec())
    sid = spec.id
    mgr.connect(sid)
    assert wait_for(lambda: mgr.session.scopes[sid].frame_count > 0, 6)
    tr = mgr.workers[sid].transport

    def broken(timeout_s):
        raise DeviceProtocolError("bad data")
    tr.acquire = broken
    assert wait_for(lambda: mgr.snapshot()[sid].reconnects >= 1, 6)
    assert wait_for(lambda: mgr.session.scopes[sid].frames_total > 3, 6)


# ================================================================================================= store and recording
def frame(seq, t_ns, n=100, roll=False, settings=None):
    return ScopeFrame(t_ns=t_ns, sample_rate=1e6, trigger_index=0 if roll else n // 2,
                      channels={"CH1": np.arange(n, dtype=np.float32) + seq, "CH2": np.full(n, -seq, np.float32)},
                      clipped={"CH1": False, "CH2": seq % 2 == 1}, triggered=not roll, roll=roll, seq=seq, settings=settings)


def test_the_store_bounds_frames_and_roll_data_and_isolates_listeners():
    st = ScopeStore("s", "Scope", max_frames=5, max_bytes=10_000, roll_capacity=1000)
    seen = []
    st.add_listener(lambda store, f: seen.append(f.seq))
    st.add_listener(lambda store, f: 1 / 0)
    for i in range(10):
        st.append(frame(i, i * 1_000_000))
    assert st.frame_count == 5 and st.latest().seq == 9 and seen == list(range(10)) and st.frames_total == 10
    assert [f.seq for f in st.frames_between(6_000_000, 7_000_000)] == [6, 7] and st.frame_near(7_400_000).seq == 7
    big = ScopeStore("s", "Scope", max_frames=100, max_bytes=2000)
    for i in range(10):
        big.append(frame(i, i * 1_000_000))
    assert big.frame_count == 2                                         # 800 bytes per frame
    for i in range(30):
        st.append(frame(100 + i, 20_000_000 + i * 100_000, n=100, roll=True))
    assert 1000 <= st.roll_samples < 1100 and st.roll_range()[1] == 23_000_000
    t, v = st.roll_rows(22_950_000, 23_000_000, "CH1")
    assert len(t) == 50 and v[-1] == 129 + 99


def test_scope_files_round_trip_and_survive_a_truncated_end(tmp_path):
    st = ScopeStore("sc", "Scope", meta={"record_frames": True})
    errors = []
    w = ScopeWriter(tmp_path, st, errors.append, record_fps=1000.0)
    st.add_listener(w)
    s1, s2 = {"timebase_s": 1e-3}, {"timebase_s": 2e-3}
    for i in range(6):
        st.append(frame(i, i * 10_000_000, settings=s1 if i < 3 else s2))
    for i in range(4):
        st.append(frame(50 + i, 100_000_000 + i * 100_000, roll=True, settings=s1))
    w.close()
    assert w.frames == 6 and w.roll_samples == 400 and errors == []
    back = open_scope_store(tmp_path, "sc", "Scope")
    assert back.frame_count == 6 and back.roll_samples == 400
    f = back.frames_between(30_000_000, 30_000_000)[0]
    assert f.seq == 3 and f.settings == s2 and back.frame_near(15_000_000).settings == s1 and f.clipped == {"CH1": False, "CH2": True}
    assert np.array_equal(f.channels["CH1"], np.arange(100, dtype=np.float32) + 3) and f.trigger_index == 50
    assert back.time_range() == (-50_000, 100_400_000)
    fp = tmp_path / "sc.frames"
    cut = tmp_path / "cut"
    cut.mkdir()
    shutil.copy(fp, cut / "sc.frames")
    with open(cut / "sc.frames", "r+b") as fh:
        fh.truncate(fp.stat().st_size - 100)
    assert len(FrameFile(cut / "sc.frames").index) == 5
    slow = ScopeStore("sl", "S")
    ws = ScopeWriter(tmp_path, slow, errors.append, record_fps=5.0)
    slow.add_listener(ws)
    for i in range(20):
        slow.append(frame(i, i * 50_000_000))                          # 20 frames per second for 1 s
    assert ws.close()["frames"] == 5


def test_a_frame_exports_as_csv(tmp_path):
    f = frame(3, 1_000_000_000)
    n = export_frame_csv(f, tmp_path / "f.csv", extra={"CH1-CH2": f.channels["CH1"] - f.channels["CH2"]})
    lines = (tmp_path / "f.csv").read_text(encoding="utf-8").splitlines()
    assert n == 100 and lines[0].startswith("# trigger at 1.000000000 s") and lines[1] == "time_s,CH1_V,CH2_V,CH1-CH2_V"
    assert [float(x) for x in lines[2].split(",")] == [-50e-6, 3.0, -3.0, 6.0] and len(lines) == 102


def test_a_recording_keeps_frames_roll_data_and_events(tmp_path, mgr):
    spec = mgr.add(sim_spec(record_fps=5.0))
    sid = spec.id
    store = mgr.session.scopes[sid]
    rec = Recorder(mgr.session, tmp_path, "scope", sources_config=lambda: [s.to_dict() for s in mgr.specs.values()], hub=mgr.hub)
    mgr.connect(sid)
    assert wait_for(lambda: store.frame_count > 0, 6)
    rec.start()
    time.sleep(1.0)
    mgr.scope_command(sid, "set_settings", {"timebase_s": 5.0})
    assert wait_for(lambda: store.roll_samples > 300, 4)
    mgr.scope_command(sid, "stop")
    time.sleep(0.2)
    mgr.disconnect_all()
    assert rec.stats()["frames"] >= 3
    path = rec.stop()
    replay = open_recording(path)
    back = replay.scopes[sid]
    assert replay.sources[sid].kind == "scope" and replay.scope_ids() == [sid]
    assert 3 <= back.frame_count <= 8 and back.roll_samples == store.roll_samples
    for seq, _t in back.frame_times():
        live = [f for f in store.frames_between(-10 ** 18, 10 ** 18) if f.seq == seq][0]
        got = back.frames_between(live.t_ns, live.t_ns)
        got = [g for g in got if g.seq == seq][0]
        assert np.array_equal(got.channels["CH1"], live.channels["CH1"]) and got.settings == live.settings
    r = store.roll_range()
    assert np.array_equal(back.roll_rows(*r, "CH2")[1], store.roll_rows(*r, "CH2")[1])
    assert [e.label for e in replay.events.all()] == ["Stop"]
    assert replay.time_extent() is not None
    replay.close()


# ================================================================================================= measurements (known answers)
def trapezoid(rate=1e6, n=5000, period=1e-3, duty=0.3, edge=10e-6, lo=0.0, hi=3.3, t0=0.0):
    """A pulse train with linear edges of ``edge`` s (0-100 %); the 50 % points are ``duty * period`` apart."""
    t = (np.arange(n) / rate + t0) % period
    up = np.clip(t / edge, 0, 1)
    down = np.clip((t - duty * period) / edge, 0, 1)
    return lo + (hi - lo) * (up - down)


def test_pulse_measurements_have_their_analytic_values():
    y = trapezoid(t0=-0.2e-3)
    m = sm.measure(y, 1e6)
    assert m["freq"] == pytest.approx(1000.0, rel=1e-6) and m["period"] == pytest.approx(1e-3, rel=1e-6)
    assert m["top"] == pytest.approx(3.3, abs=1e-9) and m["base"] == pytest.approx(0.0, abs=1e-9)
    assert m["amplitude"] == pytest.approx(3.3, abs=1e-9) and m["pk2pk"] == pytest.approx(3.3, abs=1e-9)
    assert m["pos_width"] == pytest.approx(0.3e-3, abs=1e-9) and m["neg_width"] == pytest.approx(0.7e-3, abs=1e-9)
    assert m["pos_duty"] == pytest.approx(30.0, abs=1e-4) and m["neg_duty"] == pytest.approx(70.0, abs=1e-4)
    assert m["rise"] == pytest.approx(8e-6, abs=1e-9) and m["fall"] == pytest.approx(8e-6, abs=1e-9)      # 80 % of the 10 us edge
    # one period of the trapezoid: high for 0.3 ms (+ two half edges) -> mean = 3.3 * 0.3, mean square = 3.3^2 * (0.3 - edge/3 ...)
    assert m["cycle_mean"] == pytest.approx(3.3 * 0.3, rel=1e-3)
    ms = 3.3 ** 2 * (0.3e-3 - 10e-6 + 2 * 10e-6 / 3) / 1e-3                          # flat part + two ramps (integral of x^2)
    assert m["cycle_rms"] == pytest.approx(math.sqrt(ms), rel=2e-3)
    assert m["overshoot"] == pytest.approx(0.0, abs=1e-9) and m["preshoot"] == pytest.approx(0.0, abs=1e-9)


def test_overshoot_and_preshoot_use_the_histogram_levels():
    rate = 1e6
    y = trapezoid(duty=0.5)
    t = np.arange(len(y)) / rate % 1e-3
    y = y + np.where((t >= 10e-6) & (t < 30e-6), 0.33, 0.0) - np.where((t >= 0.98e-3), 0.165, 0.0)   # +10 % after, -5 % before the rise
    m = sm.measure(y, rate)
    assert m["top"] == pytest.approx(3.3, abs=1e-9) and m["base"] == pytest.approx(0.0, abs=1e-9)
    assert m["overshoot"] == pytest.approx(10.0, abs=1e-6) and m["preshoot"] == pytest.approx(5.0, abs=1e-6)


def test_sine_measurements_and_noise_tolerance():
    rate, f, a, dc = 1e6, 1234.5, 1.0, 0.2
    t = np.arange(5000) / rate
    y = dc + a * np.sin(2 * np.pi * f * t)
    m = sm.measure(y, rate)
    assert m["freq"] == pytest.approx(f, rel=1e-5) and m["top"] == pytest.approx(m["max"]) and m["base"] == pytest.approx(m["min"])
    assert m["pk2pk"] == pytest.approx(2 * a, abs=1e-4) and m["cycle_mean"] == pytest.approx(dc, abs=2e-3)
    assert m["cycle_rms"] == pytest.approx(math.sqrt(dc ** 2 + a ** 2 / 2), rel=1e-3)
    assert m["ac_rms"] == pytest.approx(a / math.sqrt(2), rel=0.02) and m["pos_duty"] == pytest.approx(50.0, abs=0.05)
    noisy = y + np.random.default_rng(1).normal(0, 0.02, len(y))                       # 20 mV rms noise
    assert sm.measure(noisy, rate, ["freq"])["freq"] == pytest.approx(f, rel=1e-3)
    flat = sm.measure(np.full(1000, 0.7), rate)
    assert flat["mean"] == pytest.approx(0.7) and math.isnan(flat["freq"]) and math.isnan(flat["rise"]) and flat["pk2pk"] == 0.0
    assert set(sm.measure(y, rate, ["rms", "freq"])) == {"rms", "freq"}


def test_an_rc_edge_rises_in_tau_ln9():
    rate, tau = 10e6, 20e-6
    t = np.arange(5000) / rate
    y = np.where(t < 100e-6, 0.0, 1.0 - np.exp(-(t - 100e-6) / tau))
    assert sm.measure(y, rate, ["rise"])["rise"] == pytest.approx(tau * math.log(9), rel=2e-3)


def test_phase_and_delay_between_channels():
    rate, f = 1e6, 1000.0
    t = np.arange(5000) / rate
    a = np.sin(2 * np.pi * f * t)
    for deg in (60.0, -45.0, 170.0):
        b = 0.5 * np.sin(2 * np.pi * f * t - math.radians(deg))
        ph, d = sm.phase_delay(a, b, rate)
        assert ph == pytest.approx(deg, abs=0.2) and d == pytest.approx(deg / 360 / f, abs=1e-6)
    assert all(math.isnan(x) for x in sm.phase_delay(a, np.zeros(5000), rate))


def test_cursors_frames_and_math():
    f = ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=2000,
                   channels={"CH1": ((np.arange(5000) - 2000) / 1e6 * 1000).astype(np.float32), "CH2": np.full(5000, 2.0, np.float32)})
    c = sm.cursor_values(f, x1=-1e-3, x2=1e-3, y1=0.5, y2=2.0)
    assert c["dx"] == pytest.approx(2e-3) and c["inv_dx"] == pytest.approx(500.0) and c["dy"] == pytest.approx(1.5)
    assert c["channels"]["CH1"]["x1"] == pytest.approx(-1.0, abs=1e-6) and c["channels"]["CH1"]["dv"] == pytest.approx(2.0, abs=1e-6)
    assert c["channels"]["CH2"]["x2"] == 2.0 and math.isnan(sm.cursor_values(f, x1=0.0)["dx"])
    assert math.isnan(sm.value_at(f, "CH1", 10.0)) and sm.value_at(f, "CH1", 0.5e-6) == pytest.approx(0.0005, abs=1e-6)
    m = sm.measure_frame(f, "CH1", ["min", "max"], -1e-3, 1e-3)
    assert m["min"] == pytest.approx(-1.0, abs=1e-6) and m["max"] == pytest.approx(1.0, abs=1e-6)
    assert len(sm.frame_slice(f, "CH1", 1e-3, -1e-3)) == 2001 and len(sm.frame_slice(f, "CH3")) == 0
    a, b = np.array([1.0, 2.0, 3.0]), np.array([2.0, 0.0, 1.0, 9.0])
    assert list(sm.math_channel("CH1+CH2", a, b)) == [3, 2, 4] and list(sm.math_channel("CH1-CH2", a, b)) == [-1, 2, 2]
    assert list(sm.math_channel("CH2-CH1", a, b)) == [1, -2, -2] and list(sm.math_channel("CH1*CH2", a, b)) == [2, 0, 3]
    q = sm.math_channel("CH1/CH2", a, b)
    assert q[0] == 0.5 and math.isnan(q[1]) and q[2] == 3.0 and sm.math_frame(f, "CH1-CH2")[2000] == -2.0
    with pytest.raises(ValueError):
        sm.math_channel("CH1^CH2", a, b)


@pytest.mark.parametrize("window", sm.FFT_WINDOWS)
def test_the_fft_reads_a_sines_rms_value_at_its_frequency(window):
    rate, n = 1e6, 5000                                                   # 200 Hz per bin
    t = np.arange(n) / rate
    y = 0.25 + 1.0 * np.sin(2 * np.pi * 10e3 * t) + 0.1 * np.sin(2 * np.pi * 37e3 * t)
    fr, vr = sm.fft_spectrum(y, rate, window, "Vrms")
    assert fr[50] == 10e3 and vr[50] == pytest.approx(1 / math.sqrt(2), rel=1e-6) and vr[185] == pytest.approx(0.1 / math.sqrt(2), rel=1e-5)
    assert vr[0] == pytest.approx(0.25, rel=1e-6)
    fr, db = sm.fft_spectrum(y, rate, window, "dBV")
    assert db[50] == pytest.approx(-3.0103, abs=1e-4)
    peaks = sm.fft_peaks(fr, db, count=2)
    assert [round(p["freq"]) for p in peaks] == [10000, 37000] and peaks[0]["value"] == pytest.approx(-3.0103, abs=1e-3)


def test_fft_peaks_between_bins_and_the_vrms_unit():
    rate, n = 1e6, 5000
    t = np.arange(n) / rate
    y = np.sin(2 * np.pi * 10.1e3 * t)                                    # half way between two bins: the worst case
    fr, db = sm.fft_spectrum(y, rate, "blackman", "dBV")
    p = sm.fft_peaks(fr, db, count=1)[0]
    assert p["freq"] == pytest.approx(10.1e3, abs=20.0) and p["value"] == pytest.approx(-3.0103, abs=0.25)
    fr, v = sm.fft_spectrum(y, rate, "blackman", "Vrms")
    p = sm.fft_peaks(fr, v, count=1, unit="Vrms")[0]
    assert p["value"] == pytest.approx(1 / math.sqrt(2), rel=0.03)
    with pytest.raises(ValueError):
        sm.fft_spectrum(y, rate, "kaiser")


# ================================================================================================= decoders (known answers)
def uart_trace(data, baud=9600, rate=1e6, bits=8, parity="N", stop=1, hi=3.3, lo=0.0, bad_parity=(), bad_stop=(), gap_bits=3,
               noise=0.05, seed=2):
    spb = rate / baud
    levels, starts = [1] * int(10 * spb), []
    t = float(len(levels))
    for k, byte in enumerate(data):
        frame = [0] + [(byte >> i) & 1 for i in range(bits)]
        if parity != "N":
            ones = sum(frame[1:])
            p = ones % 2 if parity == "E" else 1 - ones % 2
            frame.append(1 - p if k in bad_parity else p)
        frame += [0 if k in bad_stop else 1] * stop + [1] * gap_bits
        starts.append(int(math.ceil(t)))
        for b in frame:
            end = t + spb
            levels += [b] * (int(math.ceil(end)) - int(math.ceil(t)))
            t = end
    levels += [1] * int(10 * spb)
    y = np.where(np.array(levels) == 1, hi, lo) + np.random.default_rng(seed).normal(0, noise, len(levels))
    return y, starts


def test_uart_decoding_returns_the_bytes_at_their_positions():
    data = b"Hi!\x00\xff\x55"
    y, starts = uart_trace(data)
    pk = sm.decode_uart(y, 1e6, 9600)
    assert bytes(p.value for p in pk) == data and [p.start for p in pk] == starts
    assert not any(p.parity_error or p.frame_error for p in pk) and pk[0].text == "H" and pk[3].text == "\\x00"
    assert all(abs(p.end - (s + 10 * 1e6 / 9600)) <= 1 for p, s in zip(pk, starts))
    y, _ = uart_trace(b"AB", parity="E", bad_parity=(1,))
    pk = sm.decode_uart(y, 1e6, 9600, parity="E")
    assert [p.value for p in pk] == [65, 66] and [p.parity_error for p in pk] == [False, True]
    y, _ = uart_trace(b"AB", parity="O", stop=2)
    assert [(p.value, p.parity_error) for p in sm.decode_uart(y, 1e6, 9600, parity="O", stop=2)] == [(65, False), (66, False)]
    y, _ = uart_trace(b"xyz", bad_stop=(1,))
    assert [p.frame_error for p in sm.decode_uart(y, 1e6, 9600)] == [False, True, False]
    y, _ = uart_trace(b"RS232", hi=-6.0, lo=6.0)                                       # RS-232 levels: idle low (negative)
    assert bytes(p.value for p in sm.decode_uart(y, 1e6, 9600, idle_high=False)) == b"RS232"
    y, _ = uart_trace(b"\x01\x80", baud=115200, rate=1e6)
    assert [p.value for p in sm.decode_uart(y, 1e6, 115200, msb_first=True)] == [0x80, 0x01]
    with pytest.raises(ValueError, match="Sa/s"):
        sm.decode_uart(y, 1e6, 460800)


def i2c_trace(rate_q=10, noise=0.03):
    """START, 0x50 write, 0x12, 0xAB, repeated START, 0x50 read, 0x5A (NACK), STOP; ``rate_q`` samples per quarter clock."""
    scl, sda = [], []

    def emit(c, d, quarters=1):
        scl.extend([c] * (rate_q * quarters))
        sda.extend([d] * (rate_q * quarters))

    def byte(v, ack):
        for b in [(v >> (7 - i)) & 1 for i in range(8)] + [0 if ack else 1]:
            emit(0, b)
            emit(1, b, 2)
            emit(0, b)
    emit(1, 1, 4)
    emit(1, 0, 2)
    emit(0, 0)
    byte(0x50 << 1, True)
    byte(0x12, True)
    byte(0xAB, True)
    emit(0, 1)
    emit(1, 1, 2)
    emit(1, 0, 2)
    emit(0, 0)
    byte(0x50 << 1 | 1, True)
    byte(0x5A, False)
    emit(0, 0)
    emit(1, 0, 2)
    emit(1, 1, 4)
    rng = np.random.default_rng(3)
    return (3.3 * np.array(scl, float) + rng.normal(0, noise, len(scl)), 3.3 * np.array(sda, float) + rng.normal(0, noise, len(sda)))


def test_i2c_decoding_returns_addresses_data_acks_and_conditions():
    scl, sda = i2c_trace()
    pk = sm.decode_i2c(scl, sda, 4e6)
    assert [p.kind for p in pk] == ["start", "address", "data", "data", "restart", "address", "data", "stop"]
    assert [(p.value, p.read, p.ack) for p in pk if p.kind in ("address", "data")] == \
        [(0x50, False, True), (0x12, False, True), (0xAB, False, True), (0x50, True, True), (0x5A, False, False)]
    assert pk[0].start == 40 and pk[1].start == 80 and pk[1].end == pk[1].start + 8 * 40 + 20     # ninth clock's falling edge
    assert all(a.start <= b.start for a, b in zip(pk, pk[1:]))
    assert sm.decode_i2c(np.ones(100), np.ones(100), 4e6) == []
