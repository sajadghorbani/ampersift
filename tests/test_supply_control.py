"""PPK2 supply control (source mode): manager API, worker command path, reader process, voltage steps in the data.

Everything runs against the simulator or a fake serial API - the real PPK2 is NOT driven by these tests (setting a
voltage on a real device powers whatever is attached; that was deliberately not tried).
"""
import time

import numpy as np
import pytest

from app.core.errors import DeviceDisconnected, DeviceProtocolError, VoltageControlError
from app.core.events import KIND_EXTERNAL
from app.devices.manager import SourceManager
from app.devices.proc_reader import Ppk2ProcessTransport
from app.devices.ppk2_decode import Ppk2Decoder
from app.devices.specs import KIND_PPK2, Ppk2Params, SimParams, SourceSpec
from app.devices.transports import Ppk2Transport
from app.devices.voltage_program import Program, Segment, VoltageRunner
from app.storage.power_stream import PowerStream
from app.storage.session import Session


def make_mgr(mode="source"):
    sess = Session("t", retention_s=30.0)
    mgr = SourceManager(sess)
    spec = SourceSpec.new(KIND_PPK2, "Sim", simulated=True)
    spec.sim = SimParams(seed=1, sleep_ua=100.0, noise_pct=0.5).to_dict()
    spec.params = Ppk2Params(mode=mode, source_mv=3300).to_dict()
    mgr.add(spec)
    return sess, mgr, spec


def wait_running(mgr, sid, seconds=8):
    end = time.time() + seconds
    while time.time() < end and mgr.snapshot()[sid].state.value != "running":
        time.sleep(0.05)
    assert mgr.snapshot()[sid].state.value == "running"


def sleep_floor(stream, seconds):
    """Quiet-current level over the last ``seconds`` (the minimum of the per-column means)."""
    a, b = stream.time_range()
    env = stream.query_envelope(b - seconds * 1e9, b, 200)[0]
    return float(np.nanpercentile(env.mean, 10))


def test_voltage_commands_reach_the_device_are_remembered_and_marked(monkeypatch):
    sess, mgr, spec = make_mgr("source")
    mgr.connect(spec.id)
    wait_running(mgr, spec.id)
    try:
        tr = mgr.workers[spec.id].transport
        assert mgr.set_source_voltage(spec.id, 2500) == 2500
        assert tr.voltage_history[-1][1] == 2500.0 and tr.supply_mv == 2500.0
        st = sess.streams[spec.id]
        assert st.voltage_mv == 2500.0 and st.voltage_basis == "set" and st.voltage_steps[-1][1] == 2500.0
        ev = [e for e in sess.events.all((KIND_EXTERNAL,)) if e.data.get("voltage_step")]
        assert len(ev) == 1 and ev[0].label == "2.50 V" and ev[0].data["voltage_mv"] == 2500 and ev[0].source_id == spec.id
        mgr.set_source_voltage(spec.id, 1800, mark=False)
        assert len([e for e in sess.events.all((KIND_EXTERNAL,)) if e.data.get("voltage_step")]) == 1
        assert [mv for _, mv in st.voltage_steps] == [2500.0, 1800.0]
    finally:
        mgr.shutdown()


def test_refusals_are_clear_and_nothing_is_sent():
    sess, mgr, spec = make_mgr("source")
    with pytest.raises(VoltageControlError) as ei:
        mgr.set_source_voltage(spec.id, 3000)                                  # not connected
    assert "not connected" in str(ei.value)
    mgr.connect(spec.id)
    wait_running(mgr, spec.id)
    try:
        for bad in (700, 5100, -3):
            with pytest.raises(VoltageControlError) as ei:
                mgr.set_source_voltage(spec.id, bad)
            assert "outside" in str(ei.value)
        assert not mgr.workers[spec.id].transport.voltage_history
        with pytest.raises(VoltageControlError):
            mgr.set_source_voltage("nope", 3000)
    finally:
        mgr.shutdown()
    sess2, mgr2, spec2 = make_mgr("ampere")
    mgr2.connect(spec2.id)
    wait_running(mgr2, spec2.id)
    try:
        with pytest.raises(VoltageControlError) as ei:
            mgr2.set_source_voltage(spec2.id, 3000)
        assert "ampere mode" in str(ei.value) and "Source Voltage" in ei.value.hint
        with pytest.raises(VoltageControlError):
            mgr2.set_dut_power(spec2.id, False)
    finally:
        mgr2.shutdown()


def test_the_simulated_dut_follows_the_supply_and_the_dut_switch():
    sess, mgr, spec = make_mgr("source")
    mgr.connect(spec.id)
    wait_running(mgr, spec.id)
    try:
        st = sess.streams[spec.id]
        time.sleep(1.2)
        base = sleep_floor(st, 1.0)
        assert base == pytest.approx(100.0, rel=0.15)
        mgr.set_source_voltage(spec.id, 1650)
        time.sleep(1.4)
        assert sleep_floor(st, 1.0) == pytest.approx(base * 0.5, rel=0.15)
        mgr.set_dut_power(spec.id, False)
        time.sleep(1.2)
        assert sleep_floor(st, 1.0) < 1.0
        labels = [e.label for e in sess.events.all((KIND_EXTERNAL,))]
        assert "1.65 V" in labels and "DUT off" in labels
        mgr.set_dut_power(spec.id, True)
        assert "DUT on" in [e.label for e in sess.events.all((KIND_EXTERNAL,))]
    finally:
        mgr.shutdown()


def test_a_running_program_drives_the_device_step_by_step():
    sess, mgr, spec = make_mgr("source")
    mgr.connect(spec.id)
    wait_running(mgr, spec.id)
    try:
        done = []
        r = VoltageRunner(lambda mv: mgr.set_source_voltage(spec.id, mv), on_finish=done.append, time_scale=2.0)
        r.start(Program([Segment(3000, 2), Segment(2000, 2), Segment(1000, 2)], end_action="initial"))
        end = time.time() + 8
        while r.state == r.RUNNING and time.time() < end:
            time.sleep(0.05)
        assert r.state == r.FINISHED and done == ["initial"]
        tr = mgr.workers[spec.id].transport
        assert [mv for _, mv in tr.voltage_history] == [3000.0, 2000.0, 1000.0]
        gaps = np.diff([t for t, _ in tr.voltage_history])
        assert all(0.8 < g < 1.4 for g in gaps)                              # 2 s steps at 2x speed = 1 s apart
        assert [s_[1] for s_ in sess.streams[spec.id].voltage_steps] == [3000.0, 2000.0, 1000.0]
    finally:
        mgr.shutdown()


def test_energy_segments_split_at_the_voltage_steps():
    st = PowerStream("p", "P", 100_000.0, retention_s=10, voltage_mv=3300.0, voltage_basis="set")
    assert st.voltage_segments(0, 100) == [(0, 100, 3300.0)]
    st.note_voltage(30, 2000)
    st.note_voltage(70, 1000)
    segs = st.voltage_segments(0, 100)
    assert segs == [(0, 30, 3300.0), (30, 70, 2000.0), (70, 100, 1000.0)]
    assert st.voltage_segments(40, 60) == [(40, 60, 2000.0)] and st.voltage_segments(80, 90) == [(80, 90, 1000.0)]
    assert st.voltage_mv == 1000.0 and st.voltage_basis == "set"


# ------------------------------------------------------------------------------- reader process (simulated child)
def proc_transport(mode_source=True):
    sim = SimParams(seed=3, sleep_ua=100.0, noise_pct=0.5).to_dict()
    sim["_supply"] = {"source_mode": mode_source, "mv": 3300, "dut": True}
    return Ppk2ProcessTransport(Ppk2Params(port="SIM", mode="source" if mode_source else "ampere"), sim=sim)


def read_for(tr, seconds):
    buf, end = bytearray(), time.time() + seconds
    while time.time() < end:
        buf += tr.read_available()
    return bytes(buf)


def test_child_process_executes_voltage_commands_and_the_stream_survives():
    tr = proc_transport()
    tr.open()
    try:
        dec = Ppk2Decoder(tr.cal, spike_filter=False)
        before = read_for(tr, 1.0)
        tr.set_source_voltage(1650)                                          # acknowledged by the child
        after = read_for(tr, 1.2)
        assert len(before) > 300_000 and len(after) > 350_000                # no gap in the stream around the command
        m_before = np.median(dec.decode(before[: len(before) // 4 * 4]).current_ua)
        m_after = np.median(dec.decode(after[len(after) // 2 // 4 * 4:][: 400_000 // 4 * 4]).current_ua)
        assert m_after == pytest.approx(m_before * 0.5, rel=0.2)
        tr.set_dut_power(False)
        assert np.median(dec.decode(read_for(tr, 0.8)[200_000:][: 100_000 // 4 * 4]).current_ua) < 1.0
    finally:
        tr.close()


def test_child_reports_command_failures_without_dying():
    tr = proc_transport(mode_source=False)
    tr.open()
    try:
        with pytest.raises(DeviceProtocolError) as ei:
            tr.set_source_voltage(3000)
        assert "ampere" in str(ei.value)
        assert len(read_for(tr, 0.5)) > 100_000                              # still streaming
    finally:
        tr.close()
    with pytest.raises(DeviceDisconnected):
        tr.set_source_voltage(3000)


# ------------------------------------------------------------------------------- real transport, fake serial API
class FakeApi:
    def __init__(self):
        self.calls = []
        self.fail = None

    def set_source_voltage(self, mv):
        if self.fail:
            raise self.fail
        self.calls.append(("v", mv))

    def toggle_DUT_power(self, s):
        self.calls.append(("dut", s))


def test_real_transport_validates_and_forwards_to_the_library_api():
    tr = Ppk2Transport(Ppk2Params(port="COMX", mode="source"))
    with pytest.raises(DeviceDisconnected):
        tr.set_source_voltage(3000)                                           # not open
    tr.api = FakeApi()
    tr.set_source_voltage(3000.4)
    tr.set_dut_power(False)
    tr.set_dut_power(True)
    assert tr.api.calls == [("v", 3000), ("dut", "OFF"), ("dut", "ON")]
    for bad in (799, 5001):
        with pytest.raises(DeviceProtocolError):
            tr.set_source_voltage(bad)
    from serial import SerialException
    tr.api.fail = SerialException("gone")
    with pytest.raises(DeviceDisconnected):
        tr.set_source_voltage(3000)
    amp = Ppk2Transport(Ppk2Params(port="COMX", mode="ampere"))
    amp.api = FakeApi()
    with pytest.raises(DeviceProtocolError) as ei:
        amp.set_source_voltage(3000)
    assert "ampere" in str(ei.value) and amp.api.calls == []


def test_energy_over_a_window_with_programmed_voltage_steps_is_integrated_piece_by_piece():
    rate = 100_000.0
    st = PowerStream("p", "P", rate, retention_s=60, voltage_mv=3300.0, voltage_basis="set")
    st.begin_run(0)
    n = int(6 * rate)
    st.append(np.full(n, 1000.0, dtype=np.float32), None, 0)                  # 1 mA for 6 s
    st.note_voltage(int(2e9), 2000)                                           # 3.3 V for 2 s, 2.0 V for 2 s, 1.0 V for 2 s
    st.note_voltage(int(4e9), 1000)
    whole = st.stats(0, int(6e9) - 1)
    expected_uj = 1000.0 * 2.0 * 3.3 + 1000.0 * 2.0 * 2.0 + 1000.0 * 2.0 * 1.0     # I(uA) * t(s) * V = uJ
    assert whole.energy_uj == pytest.approx(expected_uj, rel=2e-3)
    assert whole.voltage_basis == "set" and whole.voltage_mv == pytest.approx(expected_uj / whole.charge_uc * 1000.0, rel=1e-6)
    one = st.stats(int(2.5e9), int(3.5e9))                                    # a window inside one step
    assert one.energy_uj == pytest.approx(1000.0 * 1.0 * 2.0, rel=5e-3) and one.voltage_mv == pytest.approx(2000.0)
    straddle = st.stats(int(1.5e9), int(2.5e9))                              # half at 3.3 V, half at 2.0 V
    assert straddle.energy_uj == pytest.approx(1000.0 * 0.5 * 3.3 + 1000.0 * 0.5 * 2.0, rel=5e-3)
    # a user-assumed voltage (ampere mode) is never overridden
    assumed = st.stats(0, int(6e9) - 1, 1800.0, "assumed")
    assert assumed.voltage_mv == 1800.0 and assumed.energy_uj == pytest.approx(assumed.charge_uc * 1.8, rel=1e-9)


def test_voltage_steps_survive_recording_and_reopening(tmp_path):
    from app.storage.recording import Recorder, open_recording
    sess, mgr, spec = make_mgr("source")
    rec = Recorder(sess, tmp_path, "vsteps", sources_config=lambda: [spec.to_dict()], hub=mgr.hub)
    mgr.connect(spec.id)
    wait_running(mgr, spec.id)
    try:
        rec.start()
        time.sleep(0.8)
        mgr.set_source_voltage(spec.id, 2000)
        time.sleep(1.0)
        mgr.set_source_voltage(spec.id, 1000)
        time.sleep(1.0)
        live = sess.streams[spec.id].stats(*sess.streams[spec.id].time_range())
    finally:
        mgr.disconnect(spec.id)
        path = rec.stop()
        mgr.shutdown()
    rs = open_recording(path)
    try:
        st = rs.streams[spec.id]
        assert [mv for _, mv in st.voltage_steps] == [2000.0, 1000.0]
        assert st.voltage_initial_mv == 3300.0
        a, b = st.time_range()
        segs = st.voltage_segments(a, b)
        assert [round(mv) for _, _, mv in segs] == [3300, 2000, 1000]
        whole = st.stats(a, b)
        assert whole.voltage_basis == "set" and 1000.0 < whole.voltage_mv < 3300.0     # charge-weighted mean supply
        assert whole.energy_uj == pytest.approx(live.energy_uj, rel=0.15)             # (the live window ends slightly later)
    finally:
        rs.close()
