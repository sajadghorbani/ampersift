"""Voltage programs: text syntax, evaluation, ramps, loops, validation and the timed runner (no hardware, no Qt)."""
import math
import time

import pytest

from app.devices.voltage_program import (MAX_MV, MIN_MV, Program, ProgramError, Segment, VoltageRunner, fmt_duration,
                                         format_text, parse_duration, parse_text, parse_voltage)


def test_the_example_from_the_requirement_parses_exactly():
    p = parse_text("2V 200min, 3V 10min, 1V 10s")
    assert [(s.mv, s.duration_s) for s in p.segments] == [(2000, 12000.0), (3000, 600.0), (1000, 10.0)]
    assert p.repeat == 1 and p.end_action == "keep" and p.cycle_s == 12610.0 and p.total_s == 12610.0


@pytest.mark.parametrize("text,mv", [("3V", 3000), ("2.5 v", 2500), ("3300mV", 3300), ("3300 mv", 3300), ("1,8V", 1800),
                                     ("3.3", 3300), ("1800", 1800), ("4 volts", 4000)])
def test_voltage_forms(text, mv):
    assert parse_voltage(text) == mv


@pytest.mark.parametrize("text,s", [("10s", 10), ("200min", 12000), ("1h30m", 5400), ("250 ms", 0.25), ("1.5h", 5400), ("90 sec", 90),
                                    ("2 hours", 7200), ("5", 5), ("1d", 86400), ("1m30s", 90)])
def test_duration_forms(text, s):
    assert parse_duration(text) == pytest.approx(s)


@pytest.mark.parametrize("bad", ["", "abc", "10 parsecs", "5 s 3"])
def test_bad_durations_are_rejected_with_a_message(bad):
    with pytest.raises(ProgramError):
        parse_duration(bad)


def test_flexible_separators_keywords_and_loops():
    p = parse_text("3.3V for 10 s then 2V 1min -> 1.8V 30s; repeat 4, then off")
    assert [(s.mv, s.duration_s) for s in p.segments] == [(3300, 10), (2000, 60), (1800, 30)]
    assert p.repeat == 4 and p.end_action == "off"
    assert parse_text("3V 5s, loop forever").repeat == 0
    assert parse_text("3V 5s, x3").repeat == 3 and parse_text("3V 5s, 2x").repeat == 2
    assert parse_text("1V 1s, 2V 1s, then return").end_action == "initial"
    assert parse_text("ramp 3V 30s").segments[0].ramp is True
    assert parse_text("").segments == []


@pytest.mark.parametrize("bad", ["3V", "banana 10s", "3V 10 lightyears", "10s 3V"])
def test_bad_steps_say_what_is_wrong(bad):
    with pytest.raises(ProgramError) as ei:
        parse_text(bad)
    assert str(ei.value)


def test_text_round_trip_is_canonical():
    p = parse_text("2V 200min, ramp 3V 10min, 1V 10s, repeat 3, then return")
    again = parse_text(format_text(p))
    assert again.to_dict() == p.to_dict()
    assert format_text(parse_text("3.3V 90s")) == "3.3 V 1 min 30 s"
    assert fmt_duration(12000) == "3 h 20 min" and fmt_duration(0.25) == "250 ms" and fmt_duration(math.inf) == "∞"
    assert fmt_duration(12610) == "3 h 30 min 10 s" and fmt_duration(3600) == "1 h" and fmt_duration(3605) == "1 h 5 s"
    assert fmt_duration(90) == "1 min 30 s" and fmt_duration(60) == "1 min" and fmt_duration(1.5) == "1.5 s"
    assert parse_duration(fmt_duration(12610)) == 12610 and parse_duration(fmt_duration(3605)) == 3605


def test_validation_limits():
    assert Program([Segment(3000, 10)]).problems() == []
    probs = Program([Segment(500, 10), Segment(6000, 10), Segment(3000, 0.01)]).problems()
    assert len(probs) == 3 and "Step 1" in probs[0] and "Step 2" in probs[1] and "Step 3" in probs[2]
    assert Program([]).problems() == ["The program has no steps."]
    with pytest.raises(ProgramError):
        Program([Segment(MAX_MV + 1, 5)]).validate()
    Program([Segment(MIN_MV, 5), Segment(MAX_MV, 5)]).validate()


def test_evaluation_ramps_loops_and_location():
    p = Program([Segment(3000, 10), Segment(1000, 20, ramp=True), Segment(2000, 10)], repeat=2)
    assert p.mv_at(0) == 3000 and p.mv_at(9.9) == 3000
    assert p.mv_at(10) == 3000 and p.mv_at(20) == pytest.approx(2000) and p.mv_at(29.99) == pytest.approx(1000, abs=2)   # ramp 3000 -> 1000
    assert p.mv_at(30) == 2000 and p.mv_at(39.9) == 2000
    assert p.mv_at(40) == 3000                                           # second cycle
    assert p.locate(45) == (1, 0, 5) and p.locate(1e9)[0] == 1           # clamped to the last cycle
    assert p.total_s == 80
    # the first segment of a later cycle ramps from the last voltage of the previous one
    q = Program([Segment(1000, 10), Segment(3000, 10, ramp=True)], repeat=2)
    assert q.mv_at(0) == 1000 and q.mv_at(10) == pytest.approx(1000) and q.mv_at(15) == pytest.approx(2000)


def test_schedule_lists_every_change_and_ramps_are_stepped():
    p = Program([Segment(3000, 10), Segment(2000, 5)], repeat=2)
    ev = list(p.schedule())
    assert [(t, mv, i, c) for t, mv, i, c in ev] == [(0, 3000, 0, 0), (10, 2000, 1, 0), (15, 3000, 0, 1), (25, 2000, 1, 1)]
    r = Program([Segment(3000, 1), Segment(1000, 20, ramp=True)])
    ev = list(r.schedule())
    ramp = [e for e in ev if e[2] == 1]
    assert ramp[0][1] <= 3000 and ramp[-1][1] == 1000 and len(ramp) == 200   # 10 mV steps, one per 100 ms, capped by the distance
    assert all(abs(a[1] - b[1]) <= 11 for a, b in zip(ramp, ramp[1:]))
    # starting in the middle: the chosen segment begins at t = 0
    s = list(Program([Segment(1000, 60), Segment(2000, 30), Segment(3000, 10)]).schedule(start_segment=1))
    assert s == [(0.0, 2000, 1, 0), (30.0, 3000, 2, 0)]
    inf = Program([Segment(1000, 1), Segment(2000, 1)], repeat=0).schedule()
    first = [next(inf) for _ in range(6)]
    assert [e[1] for e in first] == [1000, 2000] * 3 and first[-1][0] == 5


def test_a_long_repeated_program_is_valid():
    # 3 steps + a 10 s ramp (100 changes) x 1000 repeats = ~103,000 changes: the schedule is lazy, so there is no step limit
    p = Program([Segment(3300, 10), Segment(2500, 10), Segment(3300, 10, ramp=True), Segment(3300, 10)], repeat=1000)
    assert p.problems() == []


def test_runner_applies_steps_on_schedule_and_runs_the_end_action():
    calls, done = [], []
    t0 = time.monotonic()
    r = VoltageRunner(lambda mv: calls.append((round(time.monotonic() - t0, 2), mv)), on_finish=done.append, time_scale=50.0)
    prog = Program([Segment(3000, 5), Segment(2000, 10), Segment(1000, 5)], repeat=1, end_action="off")
    r.start(prog)
    end = time.time() + 5
    while r.state == r.RUNNING and time.time() < end:
        time.sleep(0.02)
    assert r.state == r.FINISHED and [mv for _, mv in calls] == [3000, 2000, 1000] and done == ["off"]
    assert [round(t * 50) for t, _ in calls][1] in range(4, 7) and [round(t * 50) for t, _ in calls][2] in range(14, 17)
    assert r.progress()["elapsed_s"] == pytest.approx(20, abs=0.5) and r.progress()["remaining_s"] == pytest.approx(0, abs=0.5)


def test_runner_pause_stop_and_error_paths():
    calls = []
    r = VoltageRunner(calls.append, time_scale=100.0)
    r.start(Program([Segment(3000, 20), Segment(2000, 20)], repeat=0))
    time.sleep(0.1)
    r.pause()
    n = len(calls)
    paused_el = r.elapsed_s()
    time.sleep(0.6)
    assert len(calls) == n and r.state == r.PAUSED and abs(r.elapsed_s() - paused_el) < 1.0     # time stands still
    r.resume()
    time.sleep(0.4)
    assert len(calls) > n and r.state == r.RUNNING
    r.stop()
    assert r.state == r.IDLE and not r.active
    m = len(calls)
    time.sleep(0.2)
    assert len(calls) == m                                                  # nothing after stop

    def boom(mv):
        raise RuntimeError("serial write failed")
    e = VoltageRunner(boom)
    e.start(Program([Segment(3000, 5)]))
    end = time.time() + 3
    while e.state == e.RUNNING and time.time() < end:
        time.sleep(0.01)
    assert e.state == e.ERROR and "serial write failed" in e.error

    with pytest.raises(ProgramError):
        VoltageRunner(lambda mv: None).start(Program([Segment(9000, 5)]))
    busy = VoltageRunner(lambda mv: None, time_scale=1.0)
    busy.start(Program([Segment(3000, 30)]))
    with pytest.raises(ProgramError):
        busy.start(Program([Segment(3000, 5)]))
    busy.stop()


def test_start_from_a_chosen_step():
    calls = []
    r = VoltageRunner(calls.append, time_scale=200.0)
    r.start(Program([Segment(1000, 100), Segment(2000, 10), Segment(3000, 10)]), start_segment=1)
    end = time.time() + 3
    while r.state == r.RUNNING and time.time() < end:
        time.sleep(0.01)
    assert calls == [2000, 3000] and r.state == r.FINISHED
