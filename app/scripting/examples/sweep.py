"""Examples: sweeps - the Sweep card's engine from a script (programs, running, pausing, several in a row)."""
from __future__ import annotations

EXAMPLES = {
    "Sweep - list what can be swept": r'''import ampersift as ap

ap.add_device("psu", simulated=True)
ap.add_device("attenuator", simulated=True)
ap.add_device("chamber", simulated=True)
ap.add_device("ppk2", simulated=True)          # in Ampere Meter mode: listed, but it cannot be swept

ap.log(f"{'key':<30}{'what':<34}{'range':<16}note")
for t in ap.sweep.targets():
    ap.log(f"{t.key:<30}{t.title:<34}{t.lo:g} .. {t.hi:g} {t.unit:<8}{t.note}")
''',

    "Sweep - a program from text, with progress": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
psu.output(True)
try:
    # the text syntax of the Sweep card: values and durations, ramp, repeat, an end action
    run = ap.sweep.run(psu, "1V 1s, ramp 4V 2s, 4V 1s, then return", wait=False, time_scale=2)
    while not run.done:
        p = run.progress()
        ap.log(f"{p['state']:<8} {p['elapsed_s']:5.1f} / {p['total_s']:.1f} s  segment {p['segment']}  value {p['value']}")
        ap.sleep(0.4)
    run.wait()                                 # raises DeviceError if the program failed
    ap.log("finished; the supply was left at", psu.status().get("vset"), "V (then return = the first value)")
finally:
    psu.output(False)
''',

    "Sweep - build a program from steps": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)

# (value, seconds) or (value, seconds, "ramp"), in the unit of the quantity; repeat=0 would repeat until stopped.
program = ap.sweep.program([(1.0, 0.5), (3.0, 1.0, "ramp"), (3.0, 0.5)], repeat=2, end="initial")
ap.log(f"{len(program.segments)} steps, {program.cycle_s:g} s a cycle, {program.total_s:g} s in all, end action {program.end_action!r}")

target = ap.sweep.target(psu)                  # the supply's voltage; ap.sweep.target(psu, "current") is its current limit
ap.log("target:", target.title, f"({target.lo:g} .. {target.hi:g} {target.unit})")
run = ap.sweep.run(target, program, time_scale=2)
ap.log("result:", run.state, "- steps are events on the charts:", [e.label for e in ap.events("external")][:6], "...")
''',

    "Sweep - pause, resume and stop": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
run = ap.sweep.run(psu, "1V 2s, 2V 2s, 3V 2s", wait=False)   # returns at once with a handle
ap.sleep(1)
ap.log("running:", run.state, f"at {run.progress()['elapsed_s']:.1f} s")

run.pause()
paused_at = run.progress()["elapsed_s"]
ap.sleep(1)
ap.log("paused:", run.state, "- the clock stood still:", abs(run.progress()["elapsed_s"] - paused_at) < 0.2)

run.resume()
ap.sleep(0.5)
run.stop()                                     # the supply keeps the value it has; no end action is done
ap.log("stopped:", run.state, "at", run.value, "V")
''',

    "Sweep - an attenuator, every channel": r'''import ampersift as ap

att = ap.add_device("attenuator", simulated=True, connect=True)
target = ap.sweep.target(att, "att:all")       # "att:2" would be channel 2 only
ap.log("sweeping", target.title, f"({target.lo:g} .. {target.hi:g} {target.unit})")

run = ap.sweep.run(target, [(0, 0.5), (20, 1.0, "ramp"), (20, 0.5)], time_scale=1)
ap.log(run.state, "- the channels are at", att.get())
''',

    "Sweep - several programs one after another": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
psu.output(True)
programs = {
    "low": "1V 0.5s, 1.5V 0.5s",
    "mid": "2.5V 0.5s, ramp 3.5V 1s",
    "high": "4.5V 0.5s, 5V 0.5s",
}
try:
    for name, text in programs.items():
        run = ap.sweep.run(psu, text, time_scale=2)
        ap.log(f"{name:<5} {run.state:<9} last value {run.value} V")
finally:
    psu.output(False)
''',

    "Sweep - check a program without running it": r'''import ampersift as ap

chamber = ap.add_device("chamber", simulated=True)       # not connected: nothing here runs
text = "25C 10min, ramp 85C 45min, 85C 1h, ramp -20C 90min, settle 1C, repeat 2, then stop"
program = ap.sweep.parse(text, chamber)

ap.log("steps:", len(program.segments), "| one cycle:", f"{program.cycle_s / 3600:.2f} h", "| whole run:", f"{program.total_s / 3600:.2f} h")
ap.log("repeat:", program.repeat, "| end action:", program.end_action, "| settle tolerance:", program.settle_tol / 1000, "C")
for i, seg in enumerate(program.segments, 1):
    ap.log(f"step {i}: {'ramp to' if seg.ramp else 'hold'} {seg.value / 1000:g} C for {seg.duration_s / 60:g} min")

try:
    ap.sweep.parse("200C 10min", chamber)      # parse accepts it ...
    ap.sweep.run(chamber, "200C 10min")        # ... run refuses a value outside the chamber's range
except ap.ScriptError as exc:
    ap.log("refused:", exc, level="warning")
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW: frozenset = frozenset()
