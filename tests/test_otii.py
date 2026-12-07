"""Qoitech Otii Arc / Arc Pro through the Otii application: the transport against the simulated Otii and against a stand-in for
the ``otii_tcp_client`` package, the worker, the manager and recording. The real Otii application and an Arc were not available;
the calls used are those of the client's documentation (see devices/otii.py)."""
import sys
import time
import types

import numpy as np
import pytest

from app.core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError, SourceState, VoltageControlError
from app.devices.manager import SourceManager
from app.devices.otii import OtiiTransport, SimOtii, make_otii_transport
from app.devices.specs import KIND_OTII, OtiiParams, SimParams, SourceSpec
from app.storage.recording import Recorder, open_recording
from app.storage.session import Session

from test_acquisition import wait_for


def sim_otii(name="Arc", **params):
    s = SourceSpec.new(KIND_OTII, name, simulated=True, **params)
    s.sim = SimParams(seed=3, period_s=0.4, phase_s=0.1).to_dict()
    return s


def fake_client_module(devices=None, connect_error=None, log=None):
    """A stand-in for ``otii_tcp_client`` whose ``otii_client.OtiiClient().connect(...)`` is a context manager."""
    log = log if log is not None else []
    otii = SimOtii(SimParams(seed=1))
    if devices is not None:
        otii.get_devices = lambda timeout=10, devicefilter=None: devices

    class Connect:
        def __init__(self, **kw):
            log.append(("connect", kw))

        def __enter__(self):
            return otii

        def __exit__(self, *a):
            log.append(("exit",))

    class OtiiClient:
        def connect(self, **kw):
            if connect_error:
                raise connect_error
            return Connect(**kw)

    client = types.ModuleType("otii_tcp_client.otii_client")
    client.OtiiClient = OtiiClient
    pkg = types.ModuleType("otii_tcp_client")
    pkg.otii_client = client
    return pkg, client, otii, log


@pytest.fixture
def installed(monkeypatch):
    pkg, client, otii, log = fake_client_module()
    monkeypatch.setitem(sys.modules, "otii_tcp_client", pkg)
    monkeypatch.setitem(sys.modules, "otii_tcp_client.otii_client", client)
    return otii, log


# ------------------------------------------------------------------------------------------------- the transport
def test_the_transport_uses_the_client_package_sets_the_arc_up_and_reads_microamperes(installed):
    otii, log = installed
    t = OtiiTransport(OtiiParams(main_voltage_v=3.0, max_current_a=0.25, samplerate=2000, range_mode="high", power_on_start=True))
    t.open()
    arc = otii.arc
    assert log[0][0] == "connect" and log[0][1]["host"] == "127.0.0.1" and log[0][1]["port"] == 1905
    assert (arc.voltage, arc.max_current, arc.range, arc.rate, arc.main_on) == (3.0, 0.25, "high", 2000, True)
    assert t.info["device"] == "Simulated Otii Arc" and t.state() == {"voltage": 3.0, "max_current": 0.25, "output": True,
                                                                      "range": "high"}
    time.sleep(0.5)
    first = t.read_available()
    assert first is not None and 800 < len(first) < 1400                       # ~0.5 s at 2000 Sa/s
    assert first.dtype == np.float64 and 0.0 <= first.min() and first.max() < 20_000    # microamperes (the simulated firmware's)
    assert abs(t.interval_s - 1 / 2000) < 1e-9
    time.sleep(0.3)
    second = t.read_available()
    assert second is not None and len(second) > 300
    t.close()
    assert ("exit",) in log and otii.arc.t_start is None                       # the recording was stopped, the connection left
    assert otii.arc.main_on is True                                            # the output is left as it was by default


def test_connecting_never_switches_the_output_on_unless_asked_and_close_can_switch_it_off(installed):
    otii, _ = installed
    t = OtiiTransport(OtiiParams(power_off_on_stop=True))
    t.open()
    assert otii.arc.main_on is False                                           # power_on_start defaults to off
    time.sleep(0.2)
    zeros = t.read_available()
    assert zeros is not None and not zeros.any()                               # output off: nothing flows
    t.set_dut_power(True)
    assert otii.arc.main_on and t.state()["output"] is True
    t.close()
    assert otii.arc.main_on is False


def test_commands_check_their_ranges(installed):
    t = OtiiTransport(OtiiParams())
    t.open()
    assert t.set_main_voltage(4.2) == 4.2 and t.set_max_current(1.5) == 1.5 and t.set_range("high") == "high"
    assert t.state()["voltage"] == 4.2 and t.state()["max_current"] == 1.5 and t.state()["range"] == "high"
    for bad in (0.4, 5.1):
        with pytest.raises(DeviceProtocolError):
            t.set_main_voltage(bad)
    with pytest.raises(DeviceProtocolError):
        t.set_max_current(0.0)
    with pytest.raises(DeviceProtocolError):
        t.set_range("turbo")
    t.close()


def test_errors_say_what_to_do(monkeypatch):
    monkeypatch.setitem(sys.modules, "otii_tcp_client", None)                  # the package is not installed
    with pytest.raises(DeviceOpenError, match="not installed") as ei:
        OtiiTransport(OtiiParams()).open()
    assert "pip install otii-tcp-client" in ei.value.hint
    pkg, client, _otii, _log = fake_client_module(connect_error=ConnectionRefusedError("refused"))
    with pytest.raises(DeviceOpenError, match="127.0.0.1:1905") as ei:
        OtiiTransport(OtiiParams(), client_module=client).open()
    assert "Automation Toolbox" in ei.value.hint
    pkg, client, _otii, log = fake_client_module(devices=[])
    with pytest.raises(DeviceOpenError, match="no Arc"):
        OtiiTransport(OtiiParams(), client_module=client).open()
    assert ("exit",) in log                                                    # a failed setup leaves no connection behind


def test_a_device_name_chooses_between_several_arcs():
    pkg, client, otii, _ = fake_client_module()
    a, b = otii.arc, type(otii.arc)(SimParams(seed=2))
    a.name, b.name, b.id = "Otii Arc 1234", "Otii Arc Pro 5678", "b"
    otii.get_devices = lambda timeout=10, devicefilter=None: [a, b]
    t = OtiiTransport(OtiiParams(device="pro"), client_module=client)
    t.open()
    assert t.device is b and t.info["device"] == "Otii Arc Pro 5678"
    t.close()


def test_a_dead_otii_application_is_a_disconnect():
    t = make_otii_transport(sim_otii())
    t.open()
    t.recording.get_channel_data_count = lambda *a: (_ for _ in ()).throw(ConnectionResetError("gone"))
    with pytest.raises(DeviceDisconnected, match="stopped answering"):
        t.read_available()
    t.close()


# ------------------------------------------------------------------------------------------------- worker and manager
@pytest.fixture
def mgr():
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def test_a_simulated_arc_is_a_power_source_like_a_ppk2(mgr):
    s = mgr.add(sim_otii(power_on_start=True, samplerate=4000))
    assert s.id in mgr.session.stream_ids() and mgr.session.streams[s.id].rate_hz == 4000
    assert mgr.session.streams[s.id].voltage_mv == 3300.0 and mgr.session.streams[s.id].voltage_basis == "set"
    assert not mgr.session.streams[s.id].with_logic
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.session.streams[s.id].total_samples > 6000, 8)
    h = mgr.snapshot()[s.id]
    assert h.state == SourceState.RUNNING and 3000 < h.rate_hz < 5200 and h.notes["device"] == "Simulated Otii Arc"
    assert h.dropped_exact == 0 and h.dropped_estimated == 0
    st = mgr.session.streams[s.id].stats(*mgr.session.streams[s.id].time_range())
    assert st is not None and st.mean_ua > 0


def test_arc_supply_control_through_the_manager(mgr):
    s = mgr.add(sim_otii())
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.snapshot()[s.id].state == SourceState.RUNNING, 8)
    assert mgr.set_source_voltage(s.id, 2500) == 2500
    assert mgr.session.streams[s.id].voltage_steps and mgr.session.streams[s.id].voltage_steps[-1][1] == 2500
    for bad in (400, 5200):
        with pytest.raises(VoltageControlError, match="outside the range"):
            mgr.set_source_voltage(s.id, bad)
    mgr.set_dut_power(s.id, True)
    assert wait_for(lambda: mgr.instrument_state(s.id).get("output") is True, 3)
    mgr.instrument_command(s.id, "set_max_current", 0.8)
    mgr.instrument_command(s.id, "set_range", "high")
    assert wait_for(lambda: mgr.instrument_state(s.id).get("max_current") == 0.8 and mgr.instrument_state(s.id)["range"] == "high", 3)
    labels = [e.label for e in mgr.session.events.all()]
    assert "2.50 V" in labels and "DUT on" in labels
    mgr.set_dut_power(s.id, False)
    assert wait_for(lambda: mgr.instrument_state(s.id).get("output") is False, 3)


def test_a_failing_otii_connection_is_retried(mgr, monkeypatch):
    import app.devices.workers as workers
    made = []
    real = workers.make_otii_transport

    def flaky(spec):
        tr = real(spec)
        if not made:
            orig = tr.read_available
            calls = {"n": 0}

            def read():
                calls["n"] += 1
                if calls["n"] > 5:
                    raise DeviceDisconnected("simulated: Otii closed")
                return orig()
            tr.read_available = read
        made.append(tr)
        return tr
    monkeypatch.setattr(workers, "make_otii_transport", flaky)
    s = mgr.add(sim_otii(power_on_start=True))
    mgr.connect(s.id)
    assert wait_for(lambda: len(made) >= 2, 10)
    stream = mgr.session.streams[s.id]
    n = stream.total_samples
    assert wait_for(lambda: stream.total_samples > n + 2000, 10)
    assert mgr.snapshot()[s.id].reconnects >= 1 and len(stream.runs) >= 2


def test_otii_data_is_recorded_and_reopened_as_a_power_stream(tmp_path, mgr):
    s = mgr.add(sim_otii(power_on_start=True))
    rec = Recorder(mgr.session, tmp_path, "otii", sources_config=lambda: [x.to_dict() for x in mgr.specs.values()], hub=mgr.hub)
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.session.streams[s.id].total_samples > 2000, 8)
    rec.start()
    time.sleep(1.2)
    mgr.disconnect_all()
    path = rec.stop()
    replay = open_recording(path)
    st = replay.streams[s.id]
    assert replay.sources[s.id].kind == "otii" and s.id in replay.stream_ids()
    assert st.rate_hz == 4000 and not st.with_logic and st.total_samples > 3000
    assert st.voltage_basis == "set"
    replay.close()
