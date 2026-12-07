"""The sweep engine beyond volts: current, attenuation and temperature profiles - text syntax, limits, ramps cut by each device's rule,
and the runner's wait-until-reached (no hardware, no Qt). The voltage specifics stay in ``test_voltage_program.py``."""
import time
from dataclasses import replace

import pytest

from app.devices.sweep import (PPK2_PROFILE, Profile, Program, ProgramError, Segment, SweepRunner, format_text, parse_text)

CURRENT = Profile("current", "A", "Current limit", "current limit", "OWON SPE6053", 0, 5000, 3, 1, 0.2, "smooth", 10, 0.25, off_label="Switch the output off")
ATT = Profile("attenuation", "dB", "Attenuation", "attenuation", "RC4DAT-6G-60", 0, 63000, 2, 250, 0.25, "smooth", 250, 0.25, drag_snap=500, off_label="")
TEMP = Profile("temperature", "°C", "Temperature", "temperature", "VT 4002", -40000, 180000, 1, 100, 5.0, "coarse", 100, 0.1, 500, 10.0,
               settle=True, drag_snap=500, off_label="Stop the chamber")


# ------------------------------------------------------------------------------------------------------ text syntax
@pytest.mark.parametrize("profile,text,values", [
    (CURRENT, "0.5A 10s, 500 mA 10s, 1 10s, 250 10s", [500, 500, 1000, 250]),
    (ATT, "12.5 dB 10s, 20dB 5s, 0 1min, 63 10s", [12500, 20000, 0, 63000]),
    (TEMP, "85C 2h, -20 °C 30min, 22.5 10min, -5 1min", [85000, -20000, 22500, -5000]),
])
def test_each_quantity_reads_its_own_units(profile, text, values):
    assert [s.value for s in parse_text(text, profile).segments] == values


def test_the_text_round_trips_in_every_profile():
    for profile, text in ((CURRENT, "0.5 A 10 s, ramp 2 A 1 min, repeat 3, then off"),
                          (ATT, "10 dB 1 min, ramp 40.25 dB 30 s, 0 dB 10 s, repeat forever, then return"),
                          (TEMP, "85 °C 2 h, ramp -20 °C 45 min, settle 1 °C, settle timeout 30 min, repeat 2, then off")):
        prog = parse_text(text, profile)
        assert format_text(prog, profile) == text
        assert parse_text(format_text(prog, profile), profile).to_dict() == prog.to_dict()


def test_a_bad_value_says_what_the_quantity_is():
    with pytest.raises(ProgramError, match="Write the attenuation and a duration, e.g. 20dB 10min"):
        parse_text("loud 10s", ATT)
    with pytest.raises(ProgramError, match="Cannot read the temperature 'hot'"):
        TEMP.parse_value("hot")
    with pytest.raises(ProgramError, match="Write the current limit and a duration"):
        parse_text("banana 10s", CURRENT)


def test_settle_words_exist_only_for_a_quantity_that_reads_back():
    assert parse_text("20C 1min, settle 0.5C, settle timeout 1h", TEMP).settle_tol == 500
    with pytest.raises(ProgramError):
        parse_text("20 dB 1min, settle 1 dB", ATT)
    assert parse_text("20C 1min, settle 1C, settle off", TEMP).settle_tol == 0


def test_the_off_end_action_has_the_words_of_the_old_chamber_syntax_too():
    assert parse_text("20C 1min, then stop", TEMP).end_action == "off"
    assert parse_text("20C 1min, chamber off", TEMP).end_action == "off"
    assert Program.from_dict({"segments": [{"c": 25.5, "duration_s": 60}], "end_action": "stop", "settle_tol_c": 0.5}).end_action == "off"
    old = Program.from_dict({"segments": [{"c": 25.5, "duration_s": 60}], "settle_tol_c": 0.5})
    assert old.segments[0].value == 25500 and old.settle_tol == 500
    assert Program.from_dict({"segments": [{"mv": 3300, "duration_s": 5}]}).segments[0].mv == 3300     # a voltage program of old


# ------------------------------------------------------------------------------------------------------------ limits
def test_limits_are_those_of_the_device_and_say_so_in_its_unit():
    probs = Program([Segment(70000, 10), Segment(10000, 0.1)]).problems(profile=ATT)
    assert len(probs) == 2 and "70 dB" in probs[0] and "0-63 dB" in probs[0] and "at least 250 ms" in probs[1]
    probs = Program([Segment(-50000, 60), Segment(20000, 1)]).problems(profile=TEMP)
    assert len(probs) == 2 and "-40 to 180 °C" in probs[0] and "at least 5 s" in probs[1]
    assert Program([Segment(5000, 10)]).problems(profile=CURRENT) == [] and len(Program([Segment(5001, 10)]).problems(profile=CURRENT)) == 1
    assert Program([Segment(70000, 10)]).problems(0, 80000, "x", ATT) == []                # a range given by hand wins


def test_values_snap_to_the_devices_step():
    assert ATT.snap(12300) == 12250 and ATT.snap(12400) == 12500 and TEMP.snap(22449) == 22400 and PPK2_PROFILE.snap(3301.4) == 3301
    assert ATT.clamp(99000) == 63000 and TEMP.clamp(-90000) == -40000


# ------------------------------------------------------------------------------------------------------------- ramps
def test_a_smooth_ramp_goes_in_the_devices_smallest_steps_a_coarse_one_in_big_slow_ones():
    assert ATT.ramp_count(0, 10000, 100) == 40 and ATT.ramp_count(0, 10000, 5) == 20 and ATT.ramp_count(0, 100, 5) == 1
    assert TEMP.ramp_count(20000, 60000, 2700) == 270 and TEMP.ramp_count(20000, 60000, 10) == 80 and TEMP.ramp_count(20000, 20000, 5) == 1
    ev = list(Program([Segment(0, 1), Segment(10000, 100, ramp=True)]).schedule(profile=ATT))
    ramp = [e for e in ev if e[2] == 1]
    assert len(ramp) == 40 and ramp[-1][1] == 10000 and all(e[1] % 250 == 0 for e in ramp)
    ev = list(Program([Segment(20000, 5), Segment(60000, 2700, ramp=True)]).schedule(profile=TEMP))
    ramp = [e for e in ev if e[2] == 1]
    assert len(ramp) == 270 and ramp[-1][1] == 60000 and all(e[1] % 100 == 0 for e in ramp) and ramp[1][0] == pytest.approx(15.0)


def test_a_ramp_in_the_first_step_starts_where_the_device_is():
    prog = Program([Segment(60000, 100, ramp=True)])
    assert [e[1] for e in prog.schedule(profile=TEMP)] == [60000] * 10                      # (no start value: no ramp to speak of)
    ev = list(prog.schedule(start_value=25000, profile=TEMP))
    assert ev[0][1] == 25500 and ev[-1][1] == 60000 and len(ev) == 70


# ------------------------------------------------------------------------------------------------------------ runner
class Plant:
    """A device that follows its setpoint with a lag (a chamber): ``actual`` moves a fraction towards it at every reading."""

    def __init__(self, v=20000.0, rate=0.5):
        self.sp, self.actual, self.rate = None, float(v), rate
        self.log = []

    def set(self, v):
        self.sp = v
        self.log.append(v)

    def read(self):
        if self.sp is not None:
            self.actual += (self.sp - self.actual) * self.rate
        return self.actual


def wait_done(r, seconds=10.0):
    end = time.time() + seconds
    while r.state in (r.RUNNING, r.PAUSED) and time.time() < end:
        time.sleep(0.01)


def test_a_step_waits_until_the_device_has_the_value_and_program_time_stands_still():
    plant, done = Plant(20000.0, 0.3), []
    r = SweepRunner(plant.set, on_finish=done.append, time_scale=200.0, get_actual=plant.read)
    prog = Program([Segment(60000, 100), Segment(25000, 100)], settle_tol=1000, end_action="off")
    r.start(prog, profile=TEMP)
    seen_settling = False
    end = time.time() + 10
    while r.state == r.RUNNING and time.time() < end:
        seen_settling = seen_settling or r.settling
        time.sleep(0.005)
    assert r.state == r.FINISHED and plant.log == [60000, 25000] and done == ["off"]
    assert seen_settling and abs(plant.actual - 25000) <= 1000 and r.progress()["elapsed_s"] <= 200 + 1e-6


def test_a_device_that_never_gets_there_ends_the_run_with_a_clear_error():
    plant = Plant(20000.0, 0.0)                                              # stuck at 20 °C
    r = SweepRunner(plant.set, time_scale=2000.0, get_actual=plant.read)
    prog = Program([Segment(60000, 10)], settle_tol=500, settle_timeout_s=60)
    r.start(prog, profile=TEMP)
    wait_done(r)
    assert r.state == r.ERROR and "did not come within 0.5 °C of 60 °C" in r.error and "last 20.0 °C" in r.error


def test_waiting_for_a_device_that_cannot_be_read_is_refused_up_front():
    with pytest.raises(ProgramError, match="actual temperature"):
        SweepRunner(lambda v: None).start(Program([Segment(60000, 10)], settle_tol=500), profile=TEMP)
    with pytest.raises(ProgramError):                                        # (a quantity that does not read back cannot wait either)
        SweepRunner(lambda v: None, get_actual=lambda: 0.0).start(Program([Segment(10000, 1)], settle_tol=500), profile=ATT)


def test_the_first_ramp_starts_from_the_actual_value_and_ramp_steps_are_not_repeated():
    plant = Plant(25000.0, 1.0)
    r = SweepRunner(plant.set, time_scale=1000.0, get_actual=plant.read)
    r.start(Program([Segment(27000, 60, ramp=True)]), profile=TEMP)
    wait_done(r)
    assert r.state == r.FINISHED and plant.log[0] == 25300 and plant.log[-1] == 27000 and len(plant.log) == len(set(plant.log))


def test_attenuation_runs_in_its_own_steps_and_end_actions_are_left_to_the_caller():
    seen, done = [], []
    r = SweepRunner(seen.append, on_finish=done.append, time_scale=500.0)
    r.start(Program([Segment(0, 5), Segment(12500, 5), Segment(63000, 5, ramp=True)], end_action="initial"), profile=ATT)
    wait_done(r)
    assert r.state == r.FINISHED and seen[:2] == [0, 12500] and seen[-1] == 63000 and done == ["initial"]
    assert all(v % 250 == 0 for v in seen)
    with pytest.raises(ProgramError, match="dB"):
        SweepRunner(lambda v: None).start(Program([Segment(64000, 5)]), profile=ATT)
    assert replace(ATT, hi=90000).hi == 90000
