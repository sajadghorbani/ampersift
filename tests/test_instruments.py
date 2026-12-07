"""Bench instruments (OWON XDM1041 multimeter, SPE6053 power supply): readings store, drivers on simulated SCPI links, workers,
supply control through the manager, recording and replay. No hardware is used; the SCPI command sets are those of the
manuals / of a community-tested SPE6103 (see devices/instruments.py)."""
import csv
import math
import time

import numpy as np
import pytest

from app.core.errors import DeviceDisconnected, DeviceProtocolError, SourceState, VoltageControlError
from app.devices.instruments import (FUNC_CHECK_EVERY, SimSpeLink, SimXdmLink, Spe6053, Xdm1041, _number, make_instrument)
from app.devices.manager import SourceManager
from app.devices.specs import KIND_METER, KIND_PSU, MeterParams, PsuParams, SourceSpec
from app.devices.voltage_program import MAX_MV, Program, Segment
from app.storage.export import export_series_csv
from app.storage.recording import Recorder, open_recording, read_manifest
from app.storage.series_stream import Channel, SeriesStream, fmt_value
from app.storage.session import Session

from test_acquisition import wait_for


# ------------------------------------------------------------------------------------------------- the readings store
def test_series_stream_windows_keep_extremes_and_statistics_are_exact():
    s = SeriesStream("m", "M", [Channel("DCV", "V")], retention_s=1e6)
    for i in range(10_000):
        s.append(i * 1_000_000, [1.0 if i != 5000 else 9.0])               # one spike
    assert s.n == 10_000 and s.time_range() == (0, 9_999_000_000)
    t, mean, lo, hi = s.window(0, 10 ** 10, 0, max_points=200)
    assert len(t) <= 200 and hi.max() == 9.0 and lo.min() == 1.0            # the spike survives decimation
    st = s.stats(0, 10 ** 10, 0)
    assert st.n == 10_000 and st.max == 9.0 and st.min == 1.0 and st.mean == pytest.approx((9999 + 9) / 10_000)
    t2, m2, l2, h2 = s.window(0, 10_000_000, 0, max_points=2000)            # few readings: returned as they are
    assert len(t2) == 11 and np.array_equal(m2, l2)
    near = s.sample_near(5_000_400_000)
    assert near is not None and near[0] == 5_000_000_000 and near[1][0] == 9.0


def test_series_stream_buckets_do_not_move_when_new_readings_arrive_and_the_window_slides():
    """A fast meter (765 readings/s) drawn in a 60 s window: the old part of the trace must not change at every redraw."""
    rate = 765.0
    s = SeriesStream("m", "M", [Channel("I", "A")], retention_s=1e6)
    rng = np.random.default_rng(3)
    t_ns = (np.arange(int(75 * rate)) / rate * 1e9).astype(np.int64) + 123_456
    phase = (t_ns / 1e9) % 0.5                                                  # a 15 ms burst every 0.5 s, with noise
    value = 0.012 + np.where(phase < 0.015, 0.015 * np.sin(np.pi * phase / 0.015), 0.0) + rng.normal(0, 0.0003, len(t_ns))
    for t, v in zip(t_ns, value):
        s.append(int(t), [float(v)])

    def frame(end_index):
        end = int(t_ns[end_index])
        return s.window(end - int(60e9 * 1.02), end, 0, 1300)
    base = int(65 * rate)
    for k in range(5):
        a, b = frame(base + k * 25), frame(base + (k + 1) * 25)                  # a redraw later: 25 new readings
        assert len(a[0]) <= 1300 and len(a[0]) > 800
        again = {int(t): (m, lo, hi) for t, m, lo, hi in zip(*b)}
        inner = range(4, len(a[0]) - 4)                                         # (the edges of the window are where buckets come and go)
        assert all(again.get(int(a[0][i])) == (a[1][i], a[2][i], a[3][i]) for i in inner)
    spike = frame(base)                                                          # the bursts are still there
    assert spike[3].max() > 0.025 and spike[2].min() < 0.0125


def test_the_bucket_width_is_a_stable_step_that_is_never_below_the_wanted_one():
    from app.storage.series_stream import bucket_ns
    assert bucket_ns(0.2) == 1 and bucket_ns(1.0) == 1
    for wanted in (3.0, 47_000_000.0, 59_999_999.9, 1e9, 6.1e10):
        w = bucket_ns(wanted)
        assert wanted <= w <= wanted * 1.19 + 1
        assert bucket_ns(wanted) == w                                           # the same window gives the same width, every time
    assert bucket_ns(47_000_000.0) == bucket_ns(47_100_000.0)                   # a tiny change of the window does not change the grid


def test_series_stream_nan_overload_is_kept_and_ignored_by_statistics_and_old_readings_keep_their_unit():
    s = SeriesStream("m", "M", [Channel("DCV", "V")], retention_s=1e6)
    s.append(1, [1.0])
    s.append(2, [math.nan])
    s.append(3, [3.0])
    st = s.stats(0, 10, 0)
    assert st.n == 2 and st.mean == 2.0
    s.set_channels([Channel("DCA", "A")], 3)
    assert s.channels_at(2)[0].unit == "V" and s.channels_at(3)[0].unit == "A" and s.channels[0].name == "DCA"
    with pytest.raises(ValueError):
        s.set_channels([Channel("a", "V"), Channel("b", "V")])


def test_series_stream_trims_old_readings_when_live_but_not_a_recording():
    live = SeriesStream("m", "M", [Channel("V", "V")], retention_s=1.0)
    kept = SeriesStream("m", "M", [Channel("V", "V")], retention_s=1.0, keep_all=True)
    for i in range(2000):
        for s in (live, kept):
            s.append(i * 10_000_000, [float(i)])                              # 100 readings / s for 20 s
    assert live.n < 400 and kept.n == 2000
    assert live.time_range()[1] == 1_999 * 10_000_000


def test_value_formatting_uses_si_prefixes_and_says_overload_for_nan():
    assert fmt_value(0.0123, "A") == "12.300 mA" and fmt_value(3.3, "V") == "3.3000 V" and fmt_value(0.0, "V") == "0.0000 V"
    assert fmt_value(4.7e-7, "F") == "470.00 nF" and fmt_value(1500.0, "Ω") == "1.5000 kΩ"
    assert fmt_value(math.nan, "V") == "overload" and fmt_value(23.456, "°C") == "23.46 °C"


# ------------------------------------------------------------------------------------------------- multimeter driver
def meter(**kw):
    link = SimXdmLink(seed=1)
    return Xdm1041(link, MeterParams(port="SIM", speed="F", **kw)), link


def test_xdm1041_identifies_configures_reads_and_follows_the_front_panel():
    drv, link = meter(function="CURR:DC")
    drv.open()
    assert drv.info["device"] == "OWON XDM1041" and link.function == "CURR:DC" and link.rate == "F"
    assert drv.channels()[0].unit == "A"
    (v,) = drv.read()
    assert 0.0 < v < 0.1                                                      # a few mA of simulated current
    drv.set_function("RES")
    assert link.function == "RES" and drv.channels()[0].unit == "Ω"
    link.function = "VOLT:AC"                                                 # somebody turns the dial
    for _ in range(FUNC_CHECK_EVERY):
        drv.read()
    assert drv.function == "VOLT:AC" and drv.channels()[0].name == "ACV"
    with pytest.raises(DeviceProtocolError):
        drv.set_function("BOGUS")
    drv.close()


def test_xdm1041_refuses_a_port_that_is_not_a_multimeter_and_reads_overload_as_nan():
    class Other(SimXdmLink):
        def _exec(self, cmd):
            return "SOMETHING,ELSE,1,2" if cmd == "*IDN?" else None
    drv = Xdm1041(Other(), MeterParams(port="SIM"))
    with pytest.raises(DeviceProtocolError, match="not an OWON XDM"):
        drv.open()
    assert _number("9.9E37") != _number("9.9E37") and _number("+3.300000E+00") == 3.3 and _number("garbage") != _number("garbage")


# ------------------------------------------------------------------------------------------------- power supply driver
def psu():
    link = SimSpeLink(seed=1, load_ohm=10.0)
    writes = []
    orig = link.write
    link.write = lambda cmd: (writes.append(cmd), orig(cmd))[1]
    return Spe6053(link, PsuParams(port="SIM")), link, writes


def test_spe6053_connecting_only_reads_and_never_switches_the_output():
    drv, link, writes = psu()
    drv.open()
    assert writes == [] and not link.out and drv.info["device"] == "OWON SPE6053"
    drv.read()
    drv.close()
    assert writes == [] and not link.out                                       # reading changed nothing either


def test_spe6053_controls_and_measures_with_a_current_limit():
    drv, link, writes = psu()
    drv.open()
    assert drv.set_voltage(12.0) == 12.0 and drv.set_current(0.5) == 0.5
    assert drv.set_output(True) is True and link.out
    for _ in range(25):
        v, i, p, vset = drv.read()
        time.sleep(0.03)
    assert vset == 12.0 and p == pytest.approx(v * i)
    assert v < 6.0                                                             # 10 ohm load, 0.5 A limit: constant-current mode (5 V)
    assert i == pytest.approx(v / 10.0, abs=0.01) and i <= 0.5 + 0.01
    assert writes == ["VOLT 12.000", "CURR 0.500", "OUTP ON"]
    assert drv.state() == {"vset": 12.0, "iset": 0.5, "output": True}
    drv.set_output(False)
    for _ in range(40):
        v = drv.read()[0]
        time.sleep(0.03)
    assert v < 0.2
    for bad in (-0.1, 60.1):
        with pytest.raises(DeviceProtocolError):
            drv.set_voltage(bad)
    with pytest.raises(DeviceProtocolError):
        drv.set_current(5.1)
    drv.close()


def test_make_instrument_chooses_the_driver_and_the_simulated_link():
    m = SourceSpec.new(KIND_METER, "M", simulated=True)
    p = SourceSpec.new(KIND_PSU, "P", simulated=True)
    assert isinstance(make_instrument(m), Xdm1041) and isinstance(make_instrument(p), Spe6053)
    assert isinstance(make_instrument(m).link, SimXdmLink)


# ------------------------------------------------------------------------------------------------- workers and manager
@pytest.fixture
def mgr():
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def sim_meter(name="DMM", **params):
    s = SourceSpec.new(KIND_METER, name, simulated=True, speed="F", **params)
    return s


def sim_psu(name="PSU"):
    return SourceSpec.new(KIND_PSU, name, simulated=True)


def test_a_simulated_multimeter_streams_readings_changes_function_and_reconnects(mgr):
    m = mgr.add(sim_meter())
    assert mgr.session.series[m.id].channels[0].unit == "V" and m.id in mgr.session.series_ids()
    mgr.connect(m.id)
    assert wait_for(lambda: mgr.session.series[m.id].n > 20, 5)
    h = mgr.snapshot()[m.id]
    assert h.state == SourceState.RUNNING and h.rate_hz > 5 and h.notes["device"] == "OWON XDM1041"
    ser = mgr.session.series[m.id]
    mgr.instrument_command(m.id, "set_function", "CURR:DC", "AUTO")
    assert wait_for(lambda: ser.channels[0].unit == "A", 3)
    assert mgr.instrument_state(m.id)["function"] == "CURR:DC"
    assert ser.channels_at(ser.time_range()[1])[0].name == "DCA" and ser.channels_at(0)[0].name == "DCV"
    mgr.reconnect(m.id)
    n = ser.n
    assert wait_for(lambda: ser.n > n + 10 and mgr.snapshot()[m.id].state == SourceState.RUNNING, 8)
    assert mgr.snapshot()[m.id].reconnects >= 1
    with pytest.raises(VoltageControlError, match="not a bench instrument"):
        mgr.instrument_command("nope", "set_function", "RES")


def test_instrument_commands_need_a_connected_instrument(mgr):
    p = mgr.add(sim_psu())
    with pytest.raises(VoltageControlError, match="not connected"):
        mgr.instrument_command(p.id, "set_output", True)
    with pytest.raises(VoltageControlError, match="not connected"):
        mgr.set_source_voltage(p.id, 5000)


def test_the_power_supply_is_driven_through_the_same_calls_as_a_ppk2_source(mgr):
    p = mgr.add(sim_psu())
    mgr.connect(p.id)
    assert wait_for(lambda: mgr.session.series[p.id].n > 5, 5)
    ser = mgr.session.series[p.id]
    assert [c.name for c in ser.channels] == ["V", "I", "P", "Vset"]
    assert mgr.set_source_voltage(p.id, 9000) == 9000                         # 9.00 V, up to 60 V
    mgr.set_dut_power(p.id, True)                                            # = output on
    assert wait_for(lambda: ser.latest()[1][0] > 7.0, 5)
    t, v = ser.rows()
    assert v[-1][3] == 9.0 and v[-1][2] == pytest.approx(v[-1][0] * v[-1][1])
    labels = [e.label for e in mgr.session.events.all()]
    assert "9.00 V" in labels and "Output on" in labels
    with pytest.raises(VoltageControlError, match="outside the range"):
        mgr.set_source_voltage(p.id, 61_000)
    mgr.instrument_command(p.id, "set_current", 0.25)
    assert wait_for(lambda: mgr.instrument_state(p.id).get("iset") == 0.25, 3)
    mgr.set_dut_power(p.id, False)
    assert wait_for(lambda: ser.latest()[1][0] < 1.0, 5)
    assert mgr.instrument_state(p.id)["output"] is False


def test_a_voltage_program_can_be_checked_against_the_range_of_a_power_supply():
    prog = Program([Segment(48_000, 1.0), Segment(3300, 1.0)])
    assert prog.problems() and "PPK2" in prog.problems()[0]                   # default: the PPK2's 0.8-5 V
    assert prog.problems(0, 60_000, "SPE6053") == []
    assert MAX_MV == 5000
    bad = Program([Segment(61_000, 1.0)]).problems(0, 60_000, "SPE6053")
    assert bad and "SPE6053 range (0-60 V)" in bad[0]


def test_readings_failing_repeatedly_end_the_connection_and_it_is_retried(mgr, monkeypatch):
    import app.devices.workers as workers
    made = []
    real = workers.make_instrument

    def flaky(spec):
        drv = real(spec)
        if not made:
            drv.link.fail_after = 15                                          # the first connection dies after 15 queries
        made.append(drv)
        return drv
    monkeypatch.setattr(workers, "make_instrument", flaky)
    m = mgr.add(sim_meter("Flaky"))
    mgr.connect(m.id)
    assert wait_for(lambda: len(made) >= 2, 10)
    ser = mgr.session.series[m.id]
    n = ser.n
    assert wait_for(lambda: ser.n > n + 20, 10)
    assert mgr.snapshot()[m.id].reconnects >= 1
    assert any("simulated unplug" in r.message for r in mgr.session.errors.snapshot())
    assert not isinstance(DeviceDisconnected("x"), VoltageControlError)


# ------------------------------------------------------------------------------------------------- recording and replay
def test_instrument_readings_are_recorded_reopened_and_exported(tmp_path, mgr):
    m, p = mgr.add(sim_meter("DMM")), mgr.add(sim_psu())
    sess = mgr.session
    rec = Recorder(sess, tmp_path, "inst", sources_config=lambda: [s.to_dict() for s in mgr.specs.values()], hub=mgr.hub)
    mgr.connect_all()
    assert wait_for(lambda: sess.series[m.id].n > 5 and sess.series[p.id].n > 3, 5)
    rec.start()
    time.sleep(0.8)
    mgr.instrument_command(m.id, "set_function", "RES", "AUTO")               # the unit changes during the recording
    time.sleep(0.8)
    rec.pause()
    time.sleep(0.4)
    rec.resume()
    time.sleep(0.5)
    mgr.disconnect_all()
    path = rec.stop()
    manifest = read_manifest(path)
    entry = next(s for s in manifest["sources"] if s["id"] == m.id)
    assert entry["kind"] == "meter" and [c["unit"] for c in entry["series"]["channels"]] == ["V"]
    assert entry["series"]["channel_history"] and entry["series"]["channel_history"][-1]["channels"][0]["unit"] == "Ω"
    assert manifest["summaries"][m.id]["rows"] > 10
    replay = open_recording(path)
    assert set(replay.series) == {m.id, p.id} and replay.sources[m.id].kind == "meter"
    src, back = sess.series[m.id], replay.series[m.id]
    assert 10 < back.n < src.n                                                # the readings of the paused stretch are not in it
    assert back.channels[0].unit == "Ω" and back.channels_at(back.time_range()[0])[0].unit == "V"
    assert replay.series[p.id].channels[3].name == "Vset"
    assert replay.time_extent() is not None
    out = tmp_path / "dmm.csv"
    rows = export_series_csv(back, out)
    with open(out, newline="", encoding="utf-8") as fh:
        lines = list(csv.reader(fh))
    assert rows == back.n and lines[0][:2] == ["time_s", "wall_s"] and lines[0][2] == "Ω [Ω]" and len(lines) == rows + 1
    replay.close()


def test_a_recording_cut_in_the_middle_of_a_reading_still_opens(tmp_path, mgr):
    m = mgr.add(sim_meter())
    rec = Recorder(mgr.session, tmp_path, "cut", sources_config=lambda: [s.to_dict() for s in mgr.specs.values()], hub=mgr.hub)
    mgr.connect(m.id)
    assert wait_for(lambda: mgr.session.series[m.id].n > 3, 5)
    rec.start()
    time.sleep(0.6)
    mgr.disconnect_all()
    path = rec.stop()
    f = path / "series" / f"{m.id}.bin"
    with open(f, "ab") as fh:
        fh.write(b"\x01\x02\x03")                                              # a torn trailing record
    replay = open_recording(path)
    assert replay.series[m.id].n > 3
    replay.close()
