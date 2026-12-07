"""Native Otii transports (``devices/otii_direct.py``): the direct Arc USB serial path and the Otii 3 ``otii_core.exe`` path.

Both are exercised against stand-ins for the vendored drivers - a fake ``otii_native.arc_serial`` module that feeds ``d:`` lines and
a fake ``otii_native.core`` module whose console pushes ``samples_view`` frames - so no hardware, no pyserial and no Otii 3
installation are needed. The wire formats themselves are documented next to the vendored modules (ARC_PROTOCOL.md /
OTII3_PROTOCOL.md)."""
import dataclasses
import os
import time

import numpy as np
import pytest

from app.devices import otii_direct
from app.devices.manager import SourceManager
from app.devices.otii import OtiiTransport, make_otii_transport
from app.devices.otii_direct import (ARC_SAMPLE_RATE, CORE_LIVE_SPAN_US, ArcSerialTransport, CoreTransport,
                                     connection_summary, find_core_exe, make_native_transport)
from app.devices.otii_native import core
from app.devices.specs import KIND_OTII, OTII_ARC_SAMPLE_RATE_HZ, OtiiParams, SourceSpec
from app.storage.session import Session

from test_acquisition import wait_for


def _assert_uA(arr, expected):
    """Float32 microampere samples: compare with a tolerance (µA * 1e6 in float32 rounds)."""
    assert arr is not None and arr.dtype == np.float32
    np.testing.assert_allclose(arr, np.asarray(expected, dtype=np.float64), rtol=1e-5, atol=1e-2)


# ============================================================================================ fake Arc serial driver
class _FakeSample:
    """One ``d:`` line: four already-decoded main-current samples in amperes (``DataSample.mc_currents``' output)."""

    def __init__(self, amps, groups=None):
        self._amps = tuple(float(a) for a in amps)
        self.groups = dict(groups or {})                     # ``DataSample.groups``: channel -> decoded fields

    def mc_currents(self, gain):
        return self._amps                                    # the transport then multiplies amperes by 1e6 for microamperes


class _FakeArc:
    """Stands in for ``otii_native.arc_serial.Arc`` (one Arc on a serial port)."""

    def __init__(self, port, *, on_data=None, on_monitor=None, on_alert=None, on_update=None, on_unexpected=None,
                 on_main_change=None, **kw):
        self.port = port
        self.on_data = on_data
        self.on_unexpected = on_unexpected
        self.on_main_change = on_main_change
        self.opened = True
        self.closed = False
        self.calls = []
        self.hw, self.fw = "1.3", "1.1.6"
        self.channels = []
        self.voltage_mv = 3300
        self.max_ma = 500
        self.range = "low"
        self.monitoring = False
        self.main_on = False
        self.started = False

    # lifecycle
    def init(self): self.calls.append(("init",))
    def get_version(self): return self.hw, self.fw
    def get_name(self): return "Fake Arc", "3"
    def commit(self): return None
    def close(self):
        self.opened = False
        self.closed = True
        self.started = False

    # settings
    def set_range(self, level): self.range = level
    def set_max_current(self, milliamps): self.max_ma = int(milliamps)
    def set_main_voltage(self, millivolts): self.voltage_mv = int(millivolts)
    def set_channel(self, channel): self.channels.append(channel)
    def get_channel_gain(self, channel): return 1_000_000_000, channel
    def uart(self, state): self.calls.append(("uart", state))
    def set_uart_baud(self, baud): self.calls.append(("uartbaud", int(baud)))
    def get_main_voltage(self): return self.voltage_mv
    def get_max_current(self): return self.max_ma
    def get_main(self): return self.main_on
    def get_requested_range(self): return self.range

    def main(self, state):
        self.main_on = state in (True, "on")
        if self.on_main_change:
            self.on_main_change(self.main_on)

    # streaming
    def monitor(self, enabled): self.monitoring = bool(enabled)

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def feed(self, amps):
        """Push one ``d:`` line into the transport, as the reader thread would."""
        if self.on_data:
            self.on_data(_FakeSample(amps))

    def feed_groups(self, amps, groups):
        """Push one ``d:`` line with the given channel groups (an ``rx`` group holds the received UART fields)."""
        if self.on_data:
            self.on_data(_FakeSample(amps, groups))

    def feed_unexpected(self, line):
        """Push one unsolicited device line (as the driver hands it to ``on_unexpected``)."""
        if self.on_unexpected:
            self.on_unexpected(line)

    def feed_lines(self, lines, amps_per_sample=1e-3):
        """Push ``lines`` four-sample ``d:`` lines (as a fast burst at the reader's pace would)."""
        for _ in range(int(lines)):
            self.feed((amps_per_sample,) * 4)


class _FakeArcModule:
    """Stands in for the vendored ``otii_native.arc_serial`` module."""

    def __init__(self, ports=()):
        self.ports = list(ports)
        self.last = None
        self.Arc = self._arc_class()

    def _arc_class(self):
        module = self

        class Arc(_FakeArc):
            def __init__(self, port, **kw):
                super().__init__(port, **kw)
                module.last = self
        return Arc

    def find_arc_ports(self):
        return list(self.ports)


# ============================================================================================ fake Otii 3 core driver
class _FakeDevice:
    type = "Arc"

    def __init__(self, dev_id="dev1", hw_id="hw1"):
        self.id, self.hw_id = dev_id, hw_id
        self.properties = {"name": "Fake Arc", "mainvolt": 3.3, "maxcur": 0.5, "highrange": False}
        self.state_properties = {"main": False}
        self.uart_enabled = False

    def uart_enable(self):
        self.uart_enabled = True

    def refresh(self):
        return self

    @property
    def main_voltage(self): return self.properties["mainvolt"]

    @main_voltage.setter
    def main_voltage(self, volts): self.properties["mainvolt"] = float(volts)

    @property
    def max_current(self): return self.properties["maxcur"]

    @max_current.setter
    def max_current(self, amps): self.properties["maxcur"] = float(amps)

    @property
    def main_on(self): return self.state_properties["main"]

    @main_on.setter
    def main_on(self, on): self.state_properties["main"] = bool(on)

    @property
    def highrange(self): return self.properties["highrange"]

    @highrange.setter
    def highrange(self, on): self.properties["highrange"] = bool(on)


class _FakeClient:
    def __init__(self):
        self.devices = {"hw1": {"id": "dev1", "hw_id": "hw1", "type": "Arc", "name": "Fake Arc"},
                        "uart1": {"id": "uart1", "hw_id": "hw1", "type": "Uart", "name": "Uart"}}
        self.project = {"measurements": [{"id": "m1", "source": {"device": "dev1", "name": "mc"}}],
                        "recordings": [{"id": "rec1"}]}
        self.outline = {"recordings": [{"id": "rec1", "range": {"from": 0, "to": 0}}]}
        self.dev = _FakeDevice()
        self.handlers = []
        self.raws = []
        self.txns = []
        self.closed = False

    def recording_end_us(self, end):
        for r in self.outline["recordings"]:
            if r["id"] == "rec1":
                r["range"]["to"] = int(end)

    def device_add(self, hw_id, timeout=8.0):
        return self.dev

    def txn(self, line, timeout=15.0):
        """Only what the UART log setup uses: adding and arming the ``rx`` measurement on the companion Uart device."""
        self.txns.append(line)
        if line.startswith("measurement add "):
            dev, channel = line.split()[2:4]
            self.project["measurements"].append({"id": "rx1", "source": {"device": dev, "name": channel, "type": "log"}})
        return True

    def add_handler(self, fn):
        self.handlers.append(fn)

    def raw(self, line):
        self.raws.append(line)

    def close(self):
        self.closed = True

    def emit(self, msg):
        for h in list(self.handlers):
            h(msg)


class _FakeProc:
    def __init__(self): self.killed = False

    def kill(self): self.killed = True


class _FakeMeasurementSession:
    instances = []
    fail_sample_rate = False

    def __init__(self, client, dev, channels, name="", color_index=2, visible=True):
        self.client = client
        self.dev = dev
        self.channels = list(channels)
        self.measurement_ids = ["m1"]
        self.recording_id = "rec1"
        self.sample_rate = int(client.sample_hz)
        self.started = self.stopped = False
        _FakeMeasurementSession.instances.append(self)

    def add_measurements(self): return self
    def arm(self, on=True): return self
    def list_sample_rates(self, channel="mc"): return [1000, 2000, 4000]
    def set_sample_rate(self, rate, measurement_id=None):
        if _FakeMeasurementSession.fail_sample_rate:
            raise RuntimeError("failed to change project")
        self.sample_rate = int(rate); return self
    def start(self, timeout=20.0): self.started = True; return self
    def stop(self, timeout=30.0): self.stopped = True; return self
    def active_recording(self): return "rec1"


class _FakeCoreModule:
    """Stands in for the vendored ``otii_native.core`` module."""

    def __init__(self, sample_hz=4000):
        self.client = _FakeClient()
        self.proc = _FakeProc()
        self.client.sample_hz = sample_hz
        self.MeasurementSession = _FakeMeasurementSession
        self.launched = {}
        _FakeMeasurementSession.instances.clear()
        _FakeMeasurementSession.fail_sample_rate = False

    def launch_core(self, simulators=0, project_dir=None, port=None, core_exe=None, console_log=None, **kw):
        self.launched = {"simulators": simulators, "project_dir": project_dir, "core_exe": core_exe,
                         "console_log": console_log}
        return self.client, self.proc, {"port": 1905, "project": project_dir, "fresh": True, "exe": core_exe}


# ============================================================================================ the direct Arc serial path
def test_arc_serial_transport_opens_sets_up_and_reads_microamperes():
    module = _FakeArcModule(["COM7"])
    p = OtiiParams(connection="arc", serial_port="COM7", main_voltage_v=3.0, max_current_a=0.25, range_mode="high",
                   power_on_start=True)
    t = ArcSerialTransport(p, arc_module=module)
    t.open()
    arc = module.last
    assert arc.channels == ["mc"] and arc.monitoring and arc.started     # the streams were started
    assert (arc.voltage_mv, arc.max_ma, arc.range, arc.main_on) == (3000, 250, "high", True)
    assert t.info["connection"] == "serial COM7" and t.info["device"] == "Fake Arc"
    assert t.interval_s == 1.0 / ARC_SAMPLE_RATE == 1.0 / OTII_ARC_SAMPLE_RATE_HZ
    assert t.state() == {"voltage": 3.0, "max_current": 0.25, "output": True, "range": "high"}

    arc.feed((1e-3, 2e-3, 3e-3, 4e-3))                                  # one line: 1..4 mA
    _assert_uA(t.read_available(), [1000.0, 2000.0, 3000.0, 4000.0])
    assert t.read_available() is None                                  # drained

    assert t.set_main_voltage(4.2) == 4.2 and arc.voltage_mv == 4200
    assert t.set_max_current(1.5) == 1.5 and arc.max_ma == 1500
    assert t.set_range("auto") == "auto" and arc.range == "low"
    assert t.set_dut_power(True) is True and arc.main_on is True
    t.close()
    assert arc.closed and not arc.started                              # stopped and the port closed
    assert arc.main_on is True                                         # power_off_on_stop defaults to off


def test_arc_serial_transport_reports_what_to_do_when_no_port_is_found():
    module = _FakeArcModule([])
    with pytest.raises(Exception) as ei:
        ArcSerialTransport(OtiiParams(connection="arc"), arc_module=module).open()
    assert "No Otii Arc on a serial port" in str(ei.value)
    assert "COM port" in getattr(ei.value, "hint", "")


def test_arc_serial_transport_can_switch_the_output_off_on_close():
    module = _FakeArcModule(["COM7"])
    t = ArcSerialTransport(OtiiParams(connection="arc", serial_port="COM7", power_off_on_stop=True), arc_module=module)
    t.open()
    assert module.last.main_on is False
    t.set_dut_power(True)
    t.close()
    assert module.last.main_on is False


# ============================================================================================ the Otii 3 core path
def _core_params(**kw):
    kw.setdefault("connection", "core")
    kw.setdefault("core_exe", __file__)                                 # an existing file so find_core_exe accepts it
    return OtiiParams(**kw)


def _samples_frame(values_ua, position_us, rate, measurement="m1", recording="rec1"):
    values = (np.asarray(values_ua, dtype=np.float32) * 1e-6).astype("<f4")   # µA -> SI amperes
    return {"type": "samples_view_binary",
            "data": {"source": {"measurement": measurement, "recording": recording},
                     "data": {"position": position_us, "sample_rate": rate, "size": len(values_ua)}},
            "_binary": values.tobytes()}


def test_core_transport_opens_sets_up_and_decodes_sample_frames():
    module = _FakeCoreModule()
    p = _core_params(main_voltage_v=3.0, max_current_a=0.25, range_mode="high", power_on_start=True, samplerate=2000)
    t = CoreTransport(p, core_module=module)
    t.open()
    dev = module.client.dev
    assert (dev.properties["mainvolt"], dev.properties["maxcur"], dev.properties["highrange"]) == (3.0, 0.25, True)
    assert dev.state_properties["main"] is True
    assert t.interval_s == 1.0 / 2000                                   # the requested rate is supported and set
    assert t.info["device"] == "Fake Arc" and t.info["connection"].startswith("otii_core")
    assert any(line.startswith("dataview rec1 m1 samples") for line in module.client.raws)
    session = _FakeMeasurementSession.instances[-1]
    assert session.started and session.channels == ["mc"]

    module.client.emit(_samples_frame([1000, 2000, 3000, 4000], 0, 2000))
    _assert_uA(t.read_available(), [1000.0, 2000.0, 3000.0, 4000.0])
    module.client.emit(_samples_frame([1000, 2000, 3000, 4000], 0, 2000))    # the same samples again
    assert t.read_available() is None                                    # index-deduplicated
    module.client.emit(_samples_frame([7000, 8000], 3000, 2000))             # samples 6..7 (position 3 ms)
    _assert_uA(t.read_available(), [7000.0, 8000.0])

    assert t.set_main_voltage(4.2) == 4.2 and dev.properties["mainvolt"] == 4.2
    assert t.set_max_current(1.5) == 1.5 and dev.properties["maxcur"] == 1.5
    assert t.set_range("auto") == "auto" and dev.properties["highrange"] is False
    assert t.set_dut_power(False) is False and dev.state_properties["main"] is False
    t.close()
    assert module.client.closed and module.proc.killed and session.stopped


def test_core_transport_ignores_frames_of_other_measurements():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(), core_module=module)
    t.open()
    module.client.emit(_samples_frame([1000, 2000], 0, 4000, measurement="other"))
    assert t.read_available() is None
    module.client.emit(_samples_frame([5, 6], 0, 4000, recording="another-recording"))
    assert t.read_available() is None
    t.close()


def test_core_transport_decodes_a_text_samples_view():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(samplerate=4000), core_module=module)
    t.open()
    module.client.emit({"type": "samples_view",
                        "data": {"source": {"measurement": "m1", "recording": "rec1"},
                                 "data": {"position": 0, "sample_rate": 4000, "data": [0.001, -0.002]}}})
    _assert_uA(t.read_available(), [1000.0, -2000.0])
    t.close()


def test_core_transport_binds_a_samples_view_and_pulls_fixed_windows():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(samplerate=4000), core_module=module)
    t.open()
    raws = module.client.raws
    assert "session show_only rec1 m1" in raws                        # the view the renderer reads statistics from
    assert "dataview rec1 m1 samples" in raws
    assert "viewport auto" not in raws                               # the whole-recording view is pushed rarely; use a fixed window
    assert not any(r.startswith("viewport fixed") for r in raws)     # no request until read_available runs

    assert t.read_available() is None                                # the window is requested, its frame arrives later
    assert f"viewport fixed 0 {CORE_LIVE_SPAN_US}" in module.client.raws
    module.client.emit(_samples_frame([10, 20, 30], 0, 4000))        # 3 samples = 750 us of the window
    _assert_uA(t.read_available(), [10.0, 20.0, 30.0])

    # the next window starts one sample before the *received* end (the core treats `from` as exclusive, so exactly-on-
    # the-boundary would drop a sample) and does not wait for the outline's coarse range.to - that keeps the feed smooth
    t._requested_at = 0.0                                            # pretend the pacing interval has elapsed
    module.client.recording_end_us(400_000)                          # an outline update that must NOT gate the window
    t.read_available()
    assert f"viewport fixed 500 {500 + CORE_LIVE_SPAN_US}" in module.client.raws
    t.close()


def test_core_transport_paces_the_window_requests():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(), core_module=module)
    t.open()
    fixed = lambda: [r for r in module.client.raws if r.startswith("viewport fixed")]
    t.read_available()
    assert len(fixed()) == 1                                         # one request, its frame not yet arrived
    t.read_available()
    t.read_available()
    assert len(fixed()) == 1                                         # and none before CORE_LIVE_MIN_INTERVAL_S elapses
    t._requested_at = 0.0
    t.read_available()
    assert len(fixed()) == 2
    t.close()


def test_the_native_transports_poll_faster_than_the_application_path():
    # OtiiWorker._pump waits ``transport.idle_wait_s`` when a poll comes back empty; the application/TCP path has none
    # and keeps its 200 ms period. A native path left on 200 ms delivered ~5 batches/s, which made the chart step.
    from app.devices.workers import OtiiWorker
    assert ArcSerialTransport.idle_wait_s <= 0.01 and CoreTransport.idle_wait_s <= 0.01
    assert not hasattr(OtiiTransport, "idle_wait_s") and OtiiWorker.POLL_S == 0.2


def test_core_open_uses_a_fresh_project_dir_and_drains_the_console():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(), core_module=module)
    t.open()
    launched = module.launched
    # ``--init save`` only creates the project for a directory that does not exist yet; an existing empty one is refused.
    assert launched["project_dir"] and not os.path.exists(launched["project_dir"])
    # the core's stdout must be drained or it stalls once the pipe fills.
    assert launched["console_log"] and os.path.isdir(os.path.dirname(launched["console_log"]))
    assert t.info["project"] == launched["project_dir"] and t.info["console log"] == launched["console_log"]
    t.close()


def test_core_transport_survives_a_sample_rate_refusal():
    module = _FakeCoreModule()
    module.MeasurementSession.fail_sample_rate = True               # the core rejects a no-op "failed to change project"
    t = CoreTransport(_core_params(samplerate=4000), core_module=module)
    t.open()                                                        # must not raise: the device's own rate is kept
    assert t.interval_s == 1.0 / 4000
    t.close()


def test_core_transport_commands_check_their_ranges():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(), core_module=module)
    t.open()
    from app.core.errors import DeviceProtocolError
    for bad in (0.4, 5.1):
        with pytest.raises(DeviceProtocolError):
            t.set_main_voltage(bad)
    with pytest.raises(DeviceProtocolError):
        t.set_max_current(0.0)
    with pytest.raises(DeviceProtocolError):
        t.set_range("turbo")
    t.close()


def test_core_transport_needs_the_core_executable(monkeypatch):
    monkeypatch.setattr(otii_direct, "find_core_exe", lambda preferred="": None)
    from app.core.errors import DeviceOpenError
    with pytest.raises(DeviceOpenError, match="otii_core.exe was not found") as ei:
        CoreTransport(_core_params(), core_module=_FakeCoreModule()).open()
    assert "Otii 3" in ei.value.hint


def test_find_core_exe_honours_a_configured_path(tmp_path):
    assert find_core_exe(str(tmp_path / "missing.exe")) is None
    exe = tmp_path / "otii_core.exe"
    exe.write_text("")
    assert find_core_exe(str(exe)) == str(exe)


def test_find_core_exe_falls_back_to_the_toolkit_copy(monkeypatch, tmp_path):
    from app.devices.otii_native import core
    monkeypatch.setattr(core, "find_core_exe", lambda extra_hints=(): None)     # nothing installed
    hint = tmp_path / "otii_core.exe"
    monkeypatch.setattr(otii_direct, "CORE_EXE_HINTS", (str(hint),))
    assert find_core_exe() is None                                             # no toolkit copy either
    hint.write_text("")
    assert find_core_exe() == str(hint)                                        # last-resort hint only


# ============================================================================================ the factory, rate and summary
def _spec(**params) -> SourceSpec:
    return SourceSpec.new(KIND_OTII, "Arc", **params)


def test_make_native_transport_chooses_the_backend_by_connection(monkeypatch):
    monkeypatch.setattr(otii_direct, "arc_ports", lambda: [])
    assert isinstance(make_native_transport(_spec(connection="arc", serial_port="COM7")), ArcSerialTransport)
    assert isinstance(make_native_transport(_spec(connection="core", core_exe=__file__)), CoreTransport)
    assert isinstance(make_native_transport(_spec(connection="auto", serial_port="COM7")), ArcSerialTransport)   # serial wins
    assert isinstance(make_native_transport(_spec(connection="auto")), CoreTransport)                            # else the core


def test_make_otii_transport_routes_app_simulated_and_native(monkeypatch):
    monkeypatch.setattr(otii_direct, "arc_ports", lambda: [])
    assert isinstance(make_otii_transport(_spec(connection="app")), OtiiTransport)
    assert isinstance(make_otii_transport(_spec(connection="arc", serial_port="COM7")), ArcSerialTransport)
    assert isinstance(make_otii_transport(_spec(connection="core", core_exe=__file__)), CoreTransport)
    sim = SourceSpec.new(KIND_OTII, "Sim", simulated=True, connection="arc")           # a simulated Arc keeps the app path
    assert isinstance(make_otii_transport(sim), OtiiTransport)


def test_the_direct_serial_path_is_a_fixed_4ksps_and_the_others_follow_the_setting():
    assert SourceSpec.new(KIND_OTII, "Arc", connection="arc").nominal_rate_hz == OTII_ARC_SAMPLE_RATE_HZ == 4000.0
    assert SourceSpec.new(KIND_OTII, "Arc", connection="app", samplerate=2000).nominal_rate_hz == 2000.0
    assert SourceSpec.new(KIND_OTII, "Arc", connection="core", samplerate=1000).nominal_rate_hz == 1000.0


def test_connection_summary_names_each_route():
    assert connection_summary(OtiiParams(connection="app", host="127.0.0.1", port=1905)) == "Otii app 127.0.0.1:1905"
    assert connection_summary(OtiiParams(connection="arc", serial_port="COM7")) == "USB serial COM7"
    assert connection_summary(OtiiParams(connection="arc")) == "USB serial auto"
    assert connection_summary(OtiiParams(connection="core")) == "otii_core.exe"
    assert connection_summary(OtiiParams(connection="auto")) == "native (auto)"


# ============================================================================================ end to end through the manager
@pytest.fixture
def mgr():
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def test_a_native_serial_arc_streams_into_the_manager(mgr, monkeypatch):
    module = _FakeArcModule(["COM7"])
    monkeypatch.setattr(otii_direct, "_import_arc", lambda: module)
    monkeypatch.setattr(otii_direct, "arc_ports", lambda: ["COM7"])
    s = mgr.add(SourceSpec.new(KIND_OTII, "Arc", simulated=False, connection="arc", serial_port="COM7",
                               power_on_start=True, samplerate=1000))          # samplerate is ignored on the serial path
    assert mgr.session.streams[s.id].rate_hz == OTII_ARC_SAMPLE_RATE_HZ
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.snapshot()[s.id].state.value == "running", 8)
    arc = module.last
    assert (arc.channels, arc.monitoring, arc.started) == (["mc"], True, True)
    arc.feed_lines(3000, amps_per_sample=1e-3)                                # 12000 samples, a constant 1 mA
    assert wait_for(lambda: mgr.session.streams[s.id].total_samples > 8000, 12)
    h = mgr.snapshot()[s.id]
    assert h.notes["connection"] == "serial COM7" and h.notes["sample rate"] == "4000 Sa/s"
    st = mgr.session.streams[s.id].stats(*mgr.session.streams[s.id].time_range())
    assert st is not None and 700 < st.mean_ua < 1300                          # ~1 mA
    mgr.disconnect(s.id)
    assert arc.closed and not arc.started


# ============================================================================================ the vendored client's waits
# `device_add` / `add_measurements` / `start` used to follow their transactions with fixed sleeps for a `state_complete`
# the core does not emit for those verbs (3 s + 2.5 s per measurement + 1 s), so a connect cost ~10 s even though every
# project change lands within microseconds of the transaction ack.  These fakes never bump `_state_rev`, so any leftover
# fixed wait would burn its whole timeout and blow the timing bound.
class _FastWaitClient:
    """The minimum of ``core.CoreClient`` that the real ``device_add`` / ``MeasurementSession`` touch."""

    def __init__(self):
        self._state_rev = 0
        self.devices = {"hw1": {"id": "dev1", "hw_id": "hw1", "type": "Arc", "name": "Fake Arc",
                                "settings": {"properties": {}}, "channels": {"outputs": [], "inputs": []}}}
        self.project = {"measurements": [], "recordings": []}
        self.outline = {"recordings": []}
        self.status = {}
        self.is_recording = False
        self.calls = []

    def txn(self, line, timeout=15.0):
        self.calls.append(line)
        if line.startswith("measurement add "):
            _, _, dev, ch = line.split()[:4]
            self.project["measurements"].append({"id": "m%d" % len(self.project["measurements"]),
                                                 "source": {"device": dev, "name": ch}})
        elif line.startswith("recording start"):
            self.project["recordings"].append({"id": "rec1"})
            self.outline["recordings"] = [{"id": "rec1", "range": {"from": 0, "to": 1000}}]
        return True

    def get_device(self, key):
        for meta in self.devices.values():
            if key in (meta.get("id"), meta.get("hw_id")):
                return core.Device(self, meta)
        return None

    def wait_for(self, predicate, timeout=10.0, poll=0.1):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate(self):
                return True
            time.sleep(poll)
        return bool(predicate(self))

    def wait_device(self, hw_id, timeout=10.0):
        self.wait_for(lambda c: c.get_device(hw_id) is not None, timeout)
        return self.get_device(hw_id)

    def wait_state(self, timeout=3.0, idle_only=True):
        rev = self._state_rev
        deadline = time.time() + timeout
        while time.time() < deadline and self._state_rev <= rev:
            time.sleep(0.05)
        return {}


class _LazyProject(dict):
    """A project whose new measurements appear only after a few reads - a device that updates it asynchronously."""

    def __init__(self, after):
        super().__init__({"measurements": [], "recordings": []})
        self._pending = []
        self._after = int(after)
        self._reads = 0

    def publish(self, entry):
        self._pending.append(entry)

    def get(self, key, default=None):
        if key == "measurements" and self._pending:
            self._reads += 1
            if self._reads >= self._after:
                self["measurements"].extend(self._pending)
                self._pending = []
        return super().get(key, default)


class _LazyClient(_FastWaitClient):
    def __init__(self, after=3):
        super().__init__()
        self.project = _LazyProject(after)

    def txn(self, line, timeout=15.0):
        self.calls.append(line)
        if line.startswith("measurement add "):
            _, _, dev, ch = line.split()[:4]
            self.project.publish({"id": "m%d" % len(self.project["measurements"]),
                                  "source": {"device": dev, "name": ch}})
            return True
        return super().txn(line, timeout)


def test_the_core_setup_waits_for_the_real_condition_not_fixed_sleeps():
    client = _FastWaitClient()
    t = time.perf_counter()
    dev = core.CoreClient.device_add(client, "hw1")                     # the real method, against the fake console
    assert dev.id == "dev1"
    session = core.MeasurementSession(client, dev, ["mc"], name="Ampersift")
    session.add_measurements()
    assert session.measurement_ids == ["m0", "m1"]                      # mc plus its invisible power companion
    assert [p[1] for p in session.measurement_pairs] == ["mc", "mp"]
    session.arm().start()
    assert session.recording_id == "rec1"
    session.stop()
    assert time.perf_counter() - t < 2.0                               # the old fixed waits alone were 3 + 2.5*2 + 1 s


# ============================================================================================ the UART log (both native paths)
def _log_view(texts, times=None, pos=1, limit=None, measurement="rx1", recording="rec1", total=None):
    times = list(times) if times is not None else [i * 1000 for i in range(len(texts))]
    events = [{"time": int(t), "data": s} for t, s in zip(times, texts)]
    return {"type": "log_view",
            "data": {"source": {"measurement": measurement, "recording": recording},
                     "events": events, "pos": pos, "limit": limit or len(events),
                     "total": total if total is not None else pos + len(events) - 1}}


def test_the_line_assembler_can_take_an_exact_line_time():
    from app.devices.uart_lines import LineAssembler
    asm = LineAssembler("auto", "utf-8", 9600, 10.0, 250, 4096, True)
    # arrival-time mode (a UART source): a line is back-dated by the wire time of its own bytes, so a long line that
    # followed a short one would be dated before it - it is held at the time of the line before (the log hub sorts by time:
    # the lines of one source must keep their order, see tests/test_uart_lines.py)
    (t1, text1, _f), = asm.feed(b"boot ok\n", 1_000_000_000)
    (t2, _text2, _f), = asm.feed(b"hello world\n", 1_000_500_000)
    assert (text1, t1) == ("boot ok", int(1_000_000_000 - 8 * asm.byte_ns))
    assert t2 == t1
    asm.reset()
    # exact mode (an Otii 3 core event carries its own recording time): the line time is taken as given
    (t1, text1, _f), = asm.feed(b"boot ok\n", 1_000_000_000, True)
    (t2, text2, _f), = asm.feed(b"hello world\n", 1_000_500_000, True)
    assert (text1, text2) == ("boot ok", "hello world")
    assert (t1, t2) == (1_000_000_000, 1_000_500_000)


def test_arc_rx_group_decoding():
    assert otii_direct._arc_rx_bytes(("65", "66", "67")) == b"ABC"          # decimal byte values
    assert otii_direct._arc_rx_bytes(("hello\\r\\n",)) == b"hello\r\n"      # literal text with escapes
    assert otii_direct._arc_rx_bytes(("a,b",)) == b"a,b"                    # a comma is rejoined: it is the group separator
    assert otii_direct._arc_rx_bytes(("300",)) == b""                       # out of byte range: not byte values, not text
    assert otii_direct._arc_rx_bytes(()) == b"" and otii_direct._arc_rx_bytes(("",)) == b""


def test_arc_serial_uart_log_setup_and_decode():
    module = _FakeArcModule(["COM7"])
    t = ArcSerialTransport(OtiiParams(connection="arc", serial_port="COM7", uart_log=True, uart_baudrate=9600),
                           arc_module=module)
    t.open()
    arc = module.last
    assert arc.channels == ["mc", "rx"]                                     # `setch rx` adds the received-data group
    assert ("uart", "on") in arc.calls and ("uartbaud", 9600) in arc.calls
    assert t.info["uart log"] == "9600 baud"

    arc.feed_groups((1e-3,) * 4, {"mc": ("1", "2", "3", "4"), "rx": ("65", "66", "67")})
    _assert_uA(t.read_available(), [1000.0] * 4)                            # the current train is unaffected
    assert t.read_log() == [(None, b"ABC")] and t.read_log() == []           # `d:` lines carry no recording clock
    arc.feed_groups((1e-3,) * 4, {"rx": ("hello\\r\\n",)})
    assert t.read_log() == [(None, b"hello\r\n")]
    arc.feed_unexpected("rx:ok:bye")                                        # the same data as an unsolicited line
    assert t.read_log() == [(None, b"bye")]
    arc.feed_unexpected("update:d:1")                                       # anything else is left to the driver
    assert t.read_log() == []
    t.close()


def test_arc_serial_uart_log_setup_is_best_effort():
    module = _FakeArcModule(["COM7"])

    class _Picky(module.Arc):
        def uart(self, state): raise RuntimeError("badarg")
        def set_uart_baud(self, baud): raise RuntimeError("badarg")

        def set_channel(self, channel):
            if channel == "rx":
                raise RuntimeError("badarg")
            super().set_channel(channel)

    module.Arc = _Picky
    t = ArcSerialTransport(OtiiParams(connection="arc", serial_port="COM7", uart_log=True), arc_module=module)
    t.open()                                                                # a refusing Arc must not fail the connect
    assert module.last.started and module.last.channels == ["mc"]
    assert "badarg" in t.info["uart log"]
    assert t.read_log() == []
    t.close()


def test_core_transport_sets_up_the_uart_log_and_decodes_log_view():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(uart_log=True, uart_baudrate=9600), core_module=module)
    t.open()
    c = module.client
    assert c.dev.uart_enabled                                                # the Arc's UART passthrough
    assert "device uart1 set_int baudrate 9600" in c.raws
    assert "measurement add uart1 rx attributes: measurement.visible false" in c.txns
    assert "measurement arm rx1" in c.txns
    assert "session show rec1 rx1" in c.raws                                 # the log measurement made visible
    assert "logview rec1 rx1 pos 1" in c.raws and "logview rec1 rx1 limit 200" in c.raws
    assert "log_viewport follow" in c.raws
    # the samples view is re-bound *after* the log measurement is shown: with the log visible first the core would drop
    # the current trace to a decimated minmax view (verified against otii_core.exe 3.0).
    last_dataview = len(c.raws) - 1 - c.raws[::-1].index("dataview rec1 m1 samples")
    assert last_dataview > c.raws.index("session show rec1 rx1")
    assert t.info["uart log"] == "9600 baud"

    c.emit(_samples_frame([1000] * 8, 0, 4000))                              # the full-rate train keeps flowing
    _assert_uA(t.read_available(), [1000.0] * 8)
    assert t.received_us == 2000                                             # the log clock anchor: 8 samples at 4 kSa/s

    c.emit(_log_view(["boot ok\n", "ready\n"], times=[1000, 2000]))
    assert t.read_log() == [(1000, b"boot ok\n"), (2000, b"ready\n")]
    assert t.read_log() == []                                                # drained
    c.emit(_log_view(["tail without a newline"], times=[3000]))
    assert t.read_log() == [(3000, b"tail without a newline\n")]             # the worker's assembler gets a whole line
    t.close()


def test_core_transport_ignores_log_views_of_other_measurements_and_recordings():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(uart_log=True), core_module=module)
    t.open()
    module.client.emit(_log_view(["x"], measurement="other"))
    module.client.emit(_log_view(["y"], recording="another-recording"))
    assert t.read_log() == []
    t.close()


def test_core_transport_without_a_uart_device_says_so():
    module = _FakeCoreModule()
    module.client.devices.pop("uart1")
    t = CoreTransport(_core_params(uart_log=True), core_module=module)
    t.open()                                                                 # no UART accessory: connect still succeeds
    assert "no UART device" in t.info["uart log"]
    assert t.read_log() == []
    t.close()


def test_core_transport_requires_no_uart_setup_when_the_log_is_off():
    module = _FakeCoreModule()
    t = CoreTransport(_core_params(), core_module=module)
    t.open()
    assert not any("uart" in line for line in module.client.raws)
    assert module.client.txns == []
    assert "uart log" not in t.info
    t.close()


def test_a_native_core_arc_publishes_its_uart_log_to_the_shared_log_store(mgr, monkeypatch):
    module = _FakeCoreModule()
    monkeypatch.setattr(otii_direct, "_import_core", lambda: module)
    monkeypatch.setattr(otii_direct, "find_core_exe", lambda preferred="": __file__)
    monkeypatch.setattr(otii_direct, "arc_ports", lambda: [])
    s = mgr.add(SourceSpec.new(KIND_OTII, "Arc", simulated=False, connection="core", core_exe=__file__,
                               uart_log=True, uart_baudrate=9600))
    assert mgr.session.sources[s.id].logs and s.id in mgr.session.uart_ids()
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.snapshot()[s.id].state.value == "running", 8)

    module.client.emit(_samples_frame([1000] * 8, 0, 4000))                  # anchor the recording clock
    assert wait_for(lambda: mgr.session.streams[s.id].total_samples >= 8, 5)
    module.client.emit(_log_view(["boot ok\n", "hello world\n"], times=[2000, 2500]))
    assert wait_for(lambda: mgr.session.log.end - mgr.session.log.start >= 3, 5)   # 2 target lines + the notice
    texts = mgr.session.log.texts(mgr.session.log.start, mgr.session.log.end)
    assert "boot ok" in texts and "hello world" in texts
    assert any(t.startswith("[UART log:") for t in texts)                    # a notice opens the capture
    seq = {t: mgr.session.log.start + i for i, t in enumerate(texts)}
    # the log events carry recording-µs; the worker places them on the session clock, so they keep their spacing exactly
    assert mgr.session.log.time_of(seq["hello world"]) - mgr.session.log.time_of(seq["boot ok"]) == 500_000
    assert mgr.session.sources[s.id].logs

    mgr.update_spec(dataclasses.replace(mgr.specs[s.id], params={**mgr.specs[s.id].params, "uart_log": False}))
    assert not mgr.session.sources[s.id].logs and s.id not in mgr.session.uart_ids()
    mgr.disconnect(s.id)


def test_measurement_add_polls_for_a_project_entry_that_arrives_late():
    client = _LazyClient(after=3)
    session = core.MeasurementSession(client, core.Device(client, client.devices["hw1"]), ["mc"], name="Ampersift")
    session.add_measurements()
    assert session.measurement_ids == ["m0", "m1"]
