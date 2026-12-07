"""Vötsch VT 4002 climate chamber: the protocol frames of the manual's Appendix A, the generic reply parser, frame building, the
simulated chamber, the serial link on a fake port, the worker / manager path, temperature programs and their runner, recording.
No real chamber was available: everything runs against simulated links."""
import math
import threading
import time
import types

import pytest

from app.core.errors import DeviceProtocolError, DeviceOpenError, VoltageControlError
from app.devices import vt4002 as vt
from app.devices.instruments import instrument_channels, make_instrument
from app.devices.manager import SourceManager
from app.devices.specs import CHAMBER_MODELS, INSTRUMENT_KINDS, KIND_CHAMBER, KIND_LABELS, ChamberParams, SourceSpec, next_color
from app.devices.temperature_program import (ChamberRunner, Program, ProgramError, Segment, fmt_c, format_text, parse_temperature,
                                              parse_text)
from app.devices.vt4002 import SimVt4002Link, Vt4002, Vt4002Link, parse_reading, write_command
from app.storage.recording import Recorder, open_recording
from app.storage.session import Session

from test_acquisition import wait_for

# the example of the manual (Appendix A, page 2): 5 analog pairs and 16 digital bits
MANUAL_READ = "0010.0 0011.2 0000.0 0011.2 0000.0 0011.2 0000.0 0011.2 0000.0 0011.2 0101010101010100"
# the example of the manual's write page (page 3) as printed; the leading bit 0 of the block is missing in the scan
MANUAL_WRITE = "$00E 0010.0 0000.0 0000.0 0000.0 0000.0 101010100010100"


def chamber(variant="16", **kw):
    link = SimVt4002Link(variant=variant, **kw)
    return Vt4002(link, ChamberParams(port="SIM")), link


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


# ------------------------------------------------------------------------------------------------- protocol frames
def test_the_manuals_read_example_parses_into_pairs_and_bits():
    r = parse_reading(MANUAL_READ + "\r")
    assert len(r.pairs) == 5 and r.pairs[0] == (10.0, 11.2) and r.nominal == 10.0 and r.actual == 11.2
    assert r.bits == "0101010101010100" and r.running and not r.alarm and r.bit(3) and not r.bit(14)
    assert vt.frame(0, "I") == "$00I\r" and vt.frame(7, "F") == "$07F\r"
    assert [vt.fmt_temp(v) for v in (10.0, 0.0, -5.2, -40.0, 180.0, -0.04, 85.04)] == \
        ["0010.0", "0000.0", "-005.2", "-040.0", "0180.0", "0000.0", "0085.0"]


def test_the_write_built_from_the_manuals_read_is_the_manuals_write_frame():
    r = parse_reading(MANUAL_READ)
    cmd = write_command(r, 10.0)
    assert vt.frame(0, cmd) == "$00E 0010.0 0000.0 0000.0 0000.0 0000.0 0101010100010100\r"
    # the manual prints the block without its first bit; the inputs (bits 2, 8, 9, 10) are zero, Temper (3) and start (1) on
    assert MANUAL_WRITE.split()[-1] == "0101010100010100"[1:]
    assert cmd.split()[-1][2] == "0" and cmd.split()[-1][8:11] == "000"


def _vtsimple_reply(running=True, n_pairs=7, n_bits=32):
    bits = ["0"] * n_bits
    bits[1] = "1" if running else "0"
    pairs = ["0025.0 0023.4"] + ["0000.0 0023.4"] * (n_pairs - 1)
    return " ".join(pairs) + " " + "".join(bits)


def test_the_130_character_reply_of_the_vtsimple_driver_parses_generically():
    text = _vtsimple_reply()
    assert len(text) == 130 and text[:6] == "0025.0" and text[7:13] == "0023.4" and text[99] == "1"
    r = parse_reading(text)
    assert len(r.pairs) == 7 and len(r.bits) == 32 and (r.nominal, r.actual, r.running) == (25.0, 23.4, True)
    cmd = write_command(r, 30.0)
    tokens = cmd.split()
    assert tokens[0] == "E" and tokens[1] == "0030.0" and tokens[2:8] == ["0000.0"] * 6 and len(tokens[8]) == 32
    assert tokens[8][1] == "1" and tokens[8][3] == "1"


@pytest.mark.parametrize("bad", ["", "\r", "garbage", "0010.0 0011.2", "0010.0 0011.2 0101", "0010.0 0011.2 0000.0 0101010101010100",
                                 "0010.0 abc 0101010101010100", "nan 0011.2 0101010101010100", "0010.0 0011.2 0101010101010102",
                                 "0010.0 0011.2 010101010101010"])
def test_replies_that_do_not_fit_are_protocol_errors_with_the_raw_text(bad):
    with pytest.raises(DeviceProtocolError) as ei:
        parse_reading(bad)
    assert repr(bad.strip()) in str(ei.value)


def test_frame_building_keeps_start_forces_temper_zeroes_inputs_and_follows_the_nominal_count():
    ones = parse_reading("0010.0 0011.2 " + "1" * 16)                       # every bit set, 1 analog pair
    assert write_command(ones, 40.0) == "E 0040.0 1101111100011111"
    stopped = parse_reading("0010.0 0011.2 0000.0 0011.2 0000000000000000")
    bits = write_command(stopped, 5.0).split()[-1]
    assert bits[1] == "0" and bits[3] == "1" and write_command(stopped, 5.0).count("0000.0") == 1      # start unchanged, Temper on
    assert write_command(stopped, 5.0, run=True).split()[-1][1] == "1" and write_command(ones, 5.0, run=False).split()[-1][1] == "0"
    assert write_command(ones).split()[1] == "0010.0"                                                    # nominal as read


# ------------------------------------------------------------------------------------------------- the driver on the simulated chamber
def test_connecting_and_polling_never_write_and_a_setpoint_keeps_the_chamber_stopped():
    drv, link = chamber()
    drv.open()
    assert drv.info["device"] == "Vötsch VT 4002" and drv.info["address"] == "00" and "5 analog" in drv.info["layout"]
    for _ in range(5):
        drv.read()
    assert link.writes == [] and drv.state()["running"] is False
    assert [c.name for c in drv.channels()] == ["T", "Tset"] and drv.channels()[0].unit == "°C"
    assert drv.set_setpoint(85.04) == 85.0
    assert link.writes[-1].split()[1] == "0085.0" and link.writes[-1].split()[-1][1] == "0"
    assert link.running is False and link.setpoint == 85.0 and drv.state()["running"] is False
    drv.set_run(True)
    assert link.running is True and link.writes[-1].split()[1] == "0085.0"
    assert drv.state() == {"setpoint": 85.0, "actual": 22.0, "running": True, "error": False, "error_text": ""} or drv.state()["running"]
    drv.set_setpoint(60.0)
    assert link.running is True                                                # the start bit stays as read
    drv.set_run(False)
    assert link.running is False


def test_the_setpoint_is_range_checked_and_a_refused_write_is_reported():
    drv, link = chamber()
    drv.open()
    for bad in (-40.5, 180.5, math.nan):
        with pytest.raises(DeviceProtocolError, match="outside"):
            drv.set_setpoint(bad)
    assert link.writes == []
    link.setpoint = 200.0                                                      # the chamber holds a setpoint outside our limits
    drv.read()
    with pytest.raises(DeviceProtocolError, match="setpoint"):
        drv.set_run(True)
    assert link.writes == [] and not link.running

    class Refusing(SimVt4002Link):
        def _exec(self, cmd):
            return "1" if cmd.startswith("E") else super()._exec(cmd)
    drv = Vt4002(Refusing(), ChamberParams(port="SIM"))
    drv.open()
    with pytest.raises(DeviceProtocolError, match="expected 0"):
        drv.set_setpoint(30.0)


def test_both_reply_layouts_work_through_the_driver():
    for variant, n_pairs, n_bits in (("16", 5, 16), ("130", 7, 32)):
        drv, link = chamber(variant)
        drv.open()
        assert f"{n_pairs} analog" in drv.info["layout"] and f"{n_bits} digital" in drv.info["layout"]
        drv.set_setpoint(30.0)
        drv.set_run(True)
        assert len(link.writes[-1].split()) == n_pairs + 2 and link.running and link.setpoint == 30.0


def test_a_thermal_model_approaches_slowly_while_running_and_drifts_to_ambient_otherwise():
    clock = FakeClock()
    drv, link = chamber(clock=clock, time_scale=1.0, rate_k_min=3.0, tau_s=60.0)
    drv.open()
    drv.set_setpoint(85.0)
    clock.t += 600
    assert drv.read()[0] == pytest.approx(22.0, abs=0.01)                      # stopped: stays at ambient
    drv.set_run(True)
    last = drv.read()[0]
    for _ in range(40):
        clock.t += 30
        a, nominal = drv.read()
        assert 0 <= a - last <= 1.5 + 1e-9 and nominal == 85.0               # at most 3 K/min = 1.5 K per 30 s
        last = a
    assert 70 < last <= 85.0
    drv.set_run(False)
    for _ in range(60):
        clock.t += 120
        drv.read()
    assert drv.read()[0] == pytest.approx(22.0, abs=2.0)


def test_an_alarm_shows_its_text_and_is_quit_only_by_command():
    drv, link = chamber()
    link.inject_error(1, "temp.limit.test space / fan")
    drv.open()
    assert drv.state()["error"] is True and "temp.limit" in drv.state()["error_text"] and "temp.limit" in drv.info["warning"]
    for _ in range(40):
        drv.read()
    assert link.error is not None and link.writes == []                        # polling never quits it
    assert drv.read_error() == ("01", "temp.limit.test space / fan")
    assert drv.quit_error() == "0" and link.error is None
    assert drv.state()["error"] is False and drv.state()["error_text"] == ""
    link.quit_enabled = False
    link.inject_error(0, "test spezimen protection")
    assert drv.quit_error() == "1" and drv.state()["error"] is True


def test_a_port_that_is_not_a_chamber_is_refused_and_closed():
    class Other(SimVt4002Link):
        def _exec(self, cmd):
            return "OWON,XDM1041,1,2" if cmd == "I" else None
    link = Other()
    with pytest.raises(DeviceProtocolError, match="Unexpected answer"):
        Vt4002(link, ChamberParams()).open()
    assert link.opened is False


# ------------------------------------------------------------------------------------------------- the serial link
class FakeSerial:
    instances = []

    def __init__(self, **kw):
        self.kw, self.sent, self.queue = kw, [], []
        FakeSerial.instances.append(self)

    def write(self, data):
        self.sent.append(data)
        if data == b"$05I\r":
            self.queue = [b"0010.0 0011.2 ", b"0101010101010100\r"]
        elif data == b"$05F\r":
            self.queue = [b"01 fan"]                                          # no terminator

    def reset_input_buffer(self):
        self.queue = []

    def read(self, n):
        return self.queue.pop(0) if self.queue else b""

    def close(self):
        pass


def test_the_serial_link_sends_cr_terminated_frames_with_a_gap_and_collects_a_reply(monkeypatch):
    monkeypatch.setattr(vt, "serial", types.SimpleNamespace(Serial=FakeSerial, SerialException=OSError))
    monkeypatch.setattr(vt, "REPLY_TIMEOUT_S", 0.3)
    link = Vt4002Link("COMX", 9600, 5)
    link.open()
    kw = FakeSerial.instances[-1].kw
    assert (kw["port"], kw["baudrate"], kw["bytesize"], kw["parity"], kw["stopbits"]) == ("COMX", 9600, 8, "N", 1)
    seen = []
    link.trace = lambda d, t: seen.append((d, t))
    t0 = time.monotonic()
    assert link.query("I") == "0010.0 0011.2 0101010101010100"
    assert link.query("I") == "0010.0 0011.2 0101010101010100"
    assert time.monotonic() - t0 >= vt.GAP_S
    assert FakeSerial.instances[-1].sent == [b"$05I\r", b"$05I\r"] and seen[0] == ("tx", "$05I\r") and seen[1][0] == "rx"
    with pytest.raises(DeviceProtocolError, match="01 fan"):
        link.query("F")
    with pytest.raises(DeviceProtocolError, match="No complete answer"):
        link.query("Q")
    link.close()
    with pytest.raises(DeviceOpenError, match="between 00 and 99"):
        Vt4002Link("COMX", 9600, 100).open()
    with pytest.raises(DeviceOpenError, match="No serial port"):
        Vt4002Link("").open()


# ------------------------------------------------------------------------------------------------- specs, worker, manager, recording
@pytest.fixture
def mgr():
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def sim_spec(**kw):
    return SourceSpec.new(KIND_CHAMBER, "Chamber", simulated=True, poll_s=0.05, **kw)


def test_the_chamber_kind_is_registered():
    spec = SourceSpec.new(KIND_CHAMBER, "C", simulated=True, address=3, min_c=-20, max_c=120)
    assert KIND_CHAMBER in INSTRUMENT_KINDS and spec.is_instrument and KIND_LABELS[KIND_CHAMBER] == "Climate chamber"
    p = spec.chamber()
    assert p.limits() == (-20.0, 120.0) and p.address == 3 and p.baudrate == 9600 and p.poll_s == 2.0 and p.label == "Vötsch VT 4002"
    assert ChamberParams().limits() == (-40.0, 180.0) and CHAMBER_MODELS["vt4002"]["baud"] == 9600
    assert [c.name for c in instrument_channels(spec)] == ["T", "Tset"] and isinstance(make_instrument(spec), Vt4002)
    assert next_color(KIND_CHAMBER, ()) and ChamberParams.from_dict(p.to_dict()) == p


def test_the_worker_and_manager_poll_set_start_stop_and_record_events(tmp_path, mgr):
    spec = mgr.add(sim_spec(min_c=-10, max_c=100))
    sid = spec.id
    rec = Recorder(mgr.session, tmp_path, "chamber", sources_config=lambda: [s.to_dict() for s in mgr.specs.values()], hub=mgr.hub)
    with pytest.raises(VoltageControlError, match="not connected"):
        mgr.set_chamber(sid, setpoint_c=30.0)
    mgr.connect(sid)
    assert wait_for(lambda: mgr.session.series[sid].n > 4, 6)
    link = mgr.workers[sid].transport.link
    assert link.writes == [] and mgr.snapshot()[sid].notes["device"] == "Vötsch VT 4002"
    assert wait_for(lambda: mgr.instrument_state(sid).get("running") is False and mgr.instrument_state(sid)["setpoint"] == 25.0, 4)
    rec.start()
    with pytest.raises(VoltageControlError, match="outside the range"):
        mgr.set_chamber(sid, setpoint_c=101.0)
    with pytest.raises(VoltageControlError, match="Nothing to set"):
        mgr.set_chamber(sid)
    with pytest.raises(VoltageControlError, match="not a climate chamber"):
        mgr.set_chamber("nope", setpoint_c=1.0)
    assert mgr.set_chamber_setpoint(sid, 40.04) == 40.0
    assert link.running is False and mgr.instrument_state(sid)["setpoint"] == 40.0          # a stopped chamber stays stopped
    state = mgr.set_chamber(sid, run=True)
    assert state["running"] is True and state["setpoint"] == 40.0 and link.running
    st = mgr.set_chamber(sid, setpoint_c=-5.0, run=False)
    assert st["setpoint"] == -5.0 and st["running"] is False
    mgr.set_chamber_setpoint(sid, 12.0, mark=False)
    mgr.instrument_command(sid, "set_setpoint", 15.0)
    assert wait_for(lambda: mgr.session.series[sid].latest()[1][1] == 15.0, 4)
    labels = [e.label for e in mgr.session.events.all()]
    assert labels == ["Setpoint 40.0 °C", "Chamber started", "Setpoint -5.0 °C", "Chamber stopped"]
    ev = mgr.session.events.all()
    assert ev[0].data == {"chamber": {"setpoint_c": 40.0}} and ev[1].data == {"chamber": {"run": True}}
    time.sleep(0.3)
    mgr.disconnect_all()
    path = rec.stop()
    replay = open_recording(path)
    ser = replay.series[sid]
    assert [c.name for c in ser.channels] == ["T", "Tset"] and ser.channels[0].unit == "°C" and ser.n > 4
    assert ser.latest()[1][1] == 15.0 and replay.sources[sid].kind == "chamber"
    assert any(e.label == "Chamber started" for e in replay.events.all())
    replay.close()


def test_an_alarm_becomes_a_health_warning_and_quit_error_is_a_command(mgr):
    spec = mgr.add(sim_spec())
    mgr.connect(spec.id)
    assert wait_for(lambda: mgr.session.series[spec.id].n > 2, 6)
    link = mgr.workers[spec.id].transport.link
    assert "warning" not in mgr.snapshot()[spec.id].notes
    link.inject_error(3, "high pressure (pre-)compressor")
    assert wait_for(lambda: "compressor" in mgr.snapshot()[spec.id].notes.get("warning", ""), 4)
    assert mgr.instrument_state(spec.id)["error"] is True
    time.sleep(0.3)
    assert link.error is not None                                                # nothing quit it
    assert mgr.instrument_command(spec.id, "quit_error") == "0"
    assert wait_for(lambda: "warning" not in mgr.snapshot()[spec.id].notes, 4)


# ------------------------------------------------------------------------------------------------- temperature programs
def test_the_text_syntax_and_its_round_trip():
    p = parse_text("85C 2h, -20C 30min, 25C 10m")
    assert [(s.c, s.duration_s, s.ramp) for s in p.segments] == [(85.0, 7200.0, False), (-20.0, 1800.0, False), (25.0, 600.0, False)]
    assert p.repeat == 1 and p.end_action == "keep" and p.settle_tol_c == 0.0 and p.total_s == 9600.0
    q = parse_text("ramp to 60C over 45min")
    assert (q.segments[0].c, q.segments[0].duration_s, q.segments[0].ramp) == (60.0, 2700.0, True)
    r = parse_text("-40 °C for 1h; 22.5 deg C 30 s -> ramp -10C 1h, settle 0.5C, settle timeout 2h, repeat 3, then stop")
    assert [s.c for s in r.segments] == [-40.0, 22.5, -10.0] and r.segments[2].ramp
    assert (r.settle_tol_c, r.settle_timeout_s, r.repeat, r.end_action) == (0.5, 7200.0, 3, "stop")
    assert parse_text("5C 10s, loop forever").repeat == 0 and parse_text("5C 10s, then return").end_action == "initial"
    assert parse_text("5C 10s, wait within 2C").settle_tol_c == 2.0 and parse_text("5C 10s, wait 1C, settle off").settle_tol_c == 0.0
    assert parse_text("").segments == []
    for prog in (p, q, r, parse_text("1C 1min, 2C 10s, repeat forever, then return")):
        assert parse_text(format_text(prog)).to_dict() == prog.to_dict()
    assert format_text(parse_text("85C 90s")) == "85 °C 1 min 30 s" and fmt_c(22.04) == "22"
    assert Program.from_dict(r.to_dict()).to_dict() == r.to_dict()
    assert Segment.from_dict(Segment(5, 10, True, "x").to_dict()) == Segment(5, 10, True, "x")


@pytest.mark.parametrize("text,c", [("85C", 85), ("-20 °C", -20), ("22.5", 22.5), ("1,5 c", 1.5), ("−5C", -5)])
def test_temperature_forms(text, c):
    assert parse_temperature(text) == c


@pytest.mark.parametrize("bad", ["85C", "banana 10s", "85C 10 lightyears", "10s 85C", "settle", "ramp 5C", "5C 10s, timeout soon"])
def test_bad_steps_say_what_is_wrong(bad):
    with pytest.raises(ProgramError) as ei:
        parse_text(bad)
    assert str(ei.value)


def test_validation_checks_range_duration_and_options():
    ok = parse_text("85C 1min, -40C 5s")
    assert ok.problems(-40, 180) == []
    msgs = " ".join(parse_text("181C 1min, 85C 4s").problems(-40, 180, "VT 4002"))
    assert "Step 1" in msgs and "VT 4002 range" in msgs and "Step 2" in msgs and "at least 5 s" in msgs
    assert "no steps" in Program().problems()[0]
    bad = Program([Segment(20, 10)], repeat=-1, end_action="explode", settle_tol_c=-1, settle_timeout_s=0)
    assert len(bad.problems()) == 4
    with pytest.raises(ProgramError):
        bad.validate()
    assert Program([Segment(20, 10)] * 3, repeat=100_000).problems() == []          # no step limit: the schedule is lazy


def test_ramps_move_by_at_most_half_a_kelvin_at_least_every_ten_seconds():
    p = Program([Segment(20, 60), Segment(40, 600, ramp=True), Segment(40, 30, ramp=True)])
    ev = list(p.schedule())
    ramp = [(t, c) for t, c, seg, _ in ev if seg == 1]
    prev_c, prev_t = 20.0, None
    for t, c in ramp:
        assert abs(c - prev_c) <= 0.5 + 1e-9 and (prev_t is None or t - prev_t <= 10 + 1e-9)
        prev_c, prev_t = c, t
    assert ramp[0][0] == 60.0 and ramp[-1][1] == 40.0 and len(ramp) == 60            # 600 s / 10 s dominates 20 K / 0.5 K = 40
    assert len([1 for e in ev if e[2] == 2]) == 3                                    # 30 s at the same temperature: every 10 s
    assert p.c_at(60 + 300) == pytest.approx(30.0) and p.c_at(0) == 20 and p.c_at(10_000) == 40
    steep = Program([Segment(0, 10), Segment(100, 100, ramp=True)])
    assert len([e for e in steep.schedule() if e[2] == 1]) == 200                    # 100 K / 0.5 K
    assert [e[1] for e in Program([Segment(5, 20, ramp=True)]).schedule(start_c=0.0)][-1] == 5.0
    assert list(Program([Segment(5, 20), Segment(7, 20)], repeat=2).schedule(start_segment=1))[0][:3] == (0.0, 7.0, 1)


def test_cycle_and_total_time():
    p = Program([Segment(1, 10), Segment(2, 20)], repeat=3)
    assert p.cycle_s == 30 and p.total_s == 90 and Program([Segment(1, 10)], repeat=0).total_s == math.inf
    assert p.locate(65) == (2, 0, 5.0) and p.locate(1000)[0] == 2


class FakeChamber:
    """Records setpoints; its actual temperature reaches the setpoint ``delay_s`` of wall time after each change."""

    def __init__(self, delay_s=0.0, start=22.0):
        self.sets, self.runs, self.delay_s = [], [], delay_s
        self.target, self.since, self.start = start, 0.0, start
        self.t0 = time.monotonic()

    def set_setpoint(self, c):
        self.sets.append((time.monotonic() - self.t0, c))
        self.start, self.target, self.since = self.get_actual(), c, time.monotonic()

    def get_actual(self):
        if self.delay_s <= 0:
            return self.target
        f = min(1.0, (time.monotonic() - self.since) / self.delay_s) if self.sets else 0.0
        return self.start + (self.target - self.start) * f

    def set_run(self, on):
        self.runs.append(on)


def run_program(text, fake, **kw):
    done = threading.Event()
    results = []
    runner = ChamberRunner(fake.set_setpoint, fake.get_actual, lambda a: (results.append(a), done.set()), set_run=fake.set_run,
                           time_scale=kw.pop("time_scale", 200.0))
    runner.start(parse_text(text) if isinstance(text, str) else text, **kw)
    assert done.wait(15), "the program did not finish"
    return runner, results


def test_a_program_runs_its_steps_in_order_and_keeps_the_last_setpoint():
    fake = FakeChamber()
    runner, results = run_program("30C 20s, 50C 20s, 10C 20s", fake)
    assert [c for _t, c in fake.sets] == [30.0, 50.0, 10.0] and results == ["keep"] and runner.state == runner.FINISHED
    assert fake.runs == [] and runner.current_c == 10.0
    times = [t for t, _c in fake.sets]
    assert times[1] - times[0] == pytest.approx(0.1, abs=0.08) and runner.progress()["remaining_s"] == 0


def test_end_actions_return_to_the_first_setpoint_or_stop_the_chamber_and_nothing_ever_starts_it():
    fake = FakeChamber()
    runner, results = run_program("30C 10s, 50C 10s, then return", fake)
    assert [c for _t, c in fake.sets] == [30.0, 50.0, 30.0] and results == ["initial"] and fake.runs == []
    fake = FakeChamber()
    runner, results = run_program("30C 10s, 50C 10s, then stop", fake)
    assert [c for _t, c in fake.sets] == [30.0, 50.0] and results == ["stop"] and fake.runs == [False]
    r = ChamberRunner(lambda c: None, lambda: 0.0)
    with pytest.raises(ProgramError, match="switch the chamber off"):
        r.start(parse_text("30C 10s, then stop"))
    with pytest.raises(ProgramError, match="actual temperature"):
        ChamberRunner(lambda c: None).start(parse_text("30C 10s, settle 1C"))
    with pytest.raises(ProgramError, match="outside"):
        r.start(parse_text("300C 10s"), lo_c=-40, hi_c=180)
    assert r.state == r.IDLE


def test_loops_repeat_the_cycle_and_a_first_ramp_starts_from_the_actual_temperature():
    fake = FakeChamber(start=20.0)
    runner, results = run_program("ramp to 21C 10s, 5C 5s, repeat 2", fake)
    sets = [c for _t, c in fake.sets]
    assert sets[0] == 20.5 or sets[0] == 21.0                                         # ramping from 20 °C, not jumping
    assert sets.count(5.0) == 2 and runner.cycle == 1 and results == ["keep"]


def test_the_hold_time_starts_when_the_actual_temperature_is_within_the_tolerance():
    fake = FakeChamber(delay_s=0.4)
    runner, results = run_program("50C 20s, 60C 20s, settle 0.5C", fake)
    t1, t2 = fake.sets[0][0], fake.sets[1][0]
    assert t2 - t1 >= 0.4 + 0.08 and results == ["keep"]                              # settle wait (0.4 s) + hold (20 s / 200)
    assert runner.progress()["elapsed_s"] == pytest.approx(40.0) and runner.settle_waited_s >= 0 and not runner.settling


def test_a_step_that_never_reaches_its_temperature_ends_the_run_with_a_message():
    fake = FakeChamber(delay_s=1e9)
    done = threading.Event()
    runner = ChamberRunner(fake.set_setpoint, fake.get_actual, lambda a: done.set(), time_scale=500.0)
    runner.start(Program([Segment(50, 20)], settle_tol_c=0.5, settle_timeout_s=60.0))
    assert done.wait(10) and runner.state == runner.ERROR
    assert "did not come within 0.5 °C of 50 °C in 1 min" in runner.error and "Step 1" in runner.error


def test_pause_resume_stop_and_a_failing_setpoint():
    fake = FakeChamber()
    runner = ChamberRunner(fake.set_setpoint, fake.get_actual, time_scale=20.0)
    runner.start(parse_text("30C 20s, 50C 20s"))
    assert wait_for(lambda: len(fake.sets) == 1, 3)
    runner.pause()
    held = runner.elapsed_s()
    time.sleep(1.5)
    assert len(fake.sets) == 1 and runner.state == runner.PAUSED and runner.elapsed_s() == pytest.approx(held, abs=0.5)
    runner.resume()
    assert wait_for(lambda: len(fake.sets) == 2, 4)
    runner.stop()
    assert runner.state == runner.IDLE and not runner.active and fake.runs == []

    def boom(c):
        raise RuntimeError("serial gone")
    failing = ChamberRunner(boom, fake.get_actual, time_scale=100.0)
    failing.start(parse_text("30C 10s"))
    assert wait_for(lambda: failing.state == failing.ERROR, 3) and "serial gone" in failing.error


def test_a_program_drives_a_simulated_chamber_through_the_manager_without_starting_it(mgr):
    spec = mgr.add(sim_spec())
    mgr.connect(spec.id)
    assert wait_for(lambda: mgr.session.series[spec.id].n > 2, 6)
    link = mgr.workers[spec.id].transport.link
    done = threading.Event()
    runner = ChamberRunner(lambda c: mgr.set_chamber_setpoint(spec.id, c, mark=False),
                           lambda: mgr.session.series[spec.id].latest()[1][0], lambda a: done.set(), time_scale=100.0)
    runner.start(parse_text("30C 10s, 35C 10s"))
    assert done.wait(10) and runner.state == runner.FINISHED
    assert link.setpoint == 35.0 and link.running is False and mgr.instrument_state(spec.id)["running"] is False
