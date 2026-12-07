"""Examples: recipes that combine devices - brown-out tests, matrices, loggers, watchdogs, reports.

Simulated devices are independent of each other (a simulated supply does not feed a simulated PPK2), so the numbers show the shape of the
script, not physics; with real instruments connected the same script measures the real thing."""
from __future__ import annotations

EXAMPLES = {
    "Recipe - brown-out test: step the supply down, watch the current": r'''import ampersift as ap

psu = ap.add_device("psu", name="Bench PSU", simulated=True, connect=True)
ppk = ap.add_device("ppk2", simulated=True, connect=True)
results = []

ap.recording.start("brownout")
try:
    psu.set_current_limit(0.1)
    psu.output(True)
    for volts in (3.3, 3.0, 2.7, 2.4):
        psu.set_voltage(volts)
        ap.marker(f"{volts} V", source=psu)
        ap.sleep(1.2)
        s = ppk.stats(seconds=1)
        results.append((volts, s["mean"], s["max"]))
        ap.log(f"{volts:.1f} V: mean {s['mean'] * 1e6:7.1f} uA, max {s['max'] * 1e3:5.2f} mA")
finally:
    psu.output(False)                          # always: also when something fails or Stop is pressed
    ap.recording.stop()

ap.export.analysis("results/brownout.json", steps=[{"volts": v, "mean_a": m, "max_a": x} for v, m, x in results])
''',

    "Recipe - test matrix: supply voltage x attenuation": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
att = ap.add_device("attenuator", simulated=True, connect=True)
meter = ap.add_device("meter", simulated=True, connect=True)

voltages = (2.5, 3.3)
losses = (0, 20, 40)
table = {}
try:
    psu.output(True)
    for v in voltages:
        psu.set_voltage(v)
        for db in losses:
            att.set_all(db)
            ap.sleep(0.4)
            table[(v, db)] = meter.measure(timeout=5)
finally:
    psu.output(False)
    att.set_all(0)

ap.log("         " + "".join(f"{db:>10} dB" for db in losses))
for v in voltages:
    ap.log(f"{v:5.1f} V  " + "".join(f"{table[(v, db)]:>13.4f}" for db in losses))
ap.export.analysis("results/matrix.json", voltages=voltages, losses_db=losses,
                   readings=[{"volts": v, "db": db, "reading": r} for (v, db), r in table.items()])
''',

    "Recipe - how long from power-on to the first log line?": r'''import ampersift as ap

psu = ap.add_device("psu", name="Target supply", simulated=True, connect=True)
uart = ap.add_device("uart", name="Target UART", simulated=True, connect=True)
psu.set_voltage(3.3)
try:
    for attempt in range(3):
        psu.output(False)
        ap.sleep(0.4)
        psu.output(True)
        t0 = ap.now()
        line = uart.wait_for("wake", timeout=10)       # a line that arrives from now on
        ap.log(f"attempt {attempt + 1}: {line.t - t0:.2f} s from output on to {line.text!r}")
finally:
    psu.output(False)
ap.log("(a simulated UART runs by itself: with a real target the time is the target's boot time)")
''',

    "Recipe - a logger (four seconds here, make it hours)": r'''import csv
import ampersift as ap

DURATION_S = 4.0                               # make it 8 * 3600 for a night
INTERVAL_S = 0.5

psu = ap.add_device("psu", simulated=True, connect=True)
ppk = ap.add_device("ppk2", simulated=True, connect=True)
meter = ap.add_device("meter", simulated=True, connect=True)
psu.set_voltage(3.3)
psu.output(True)

path = ap.resolve_path("logs/logger.csv")
path.parent.mkdir(parents=True, exist_ok=True)
rows = 0
try:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["session_s", "psu_V", "psu_I_A", "ppk_mean_A", "meter"])
        end = ap.now() + DURATION_S
        while ap.now() < end:
            s = ppk.stats(seconds=INTERVAL_S)
            writer.writerow([f"{ap.now():.2f}", psu.voltage(), psu.current(), s["mean"] if s else "", meter.read()])
            fh.flush()                         # the file is complete up to the last row, whatever happens
            rows += 1
            ap.sleep(INTERVAL_S)
finally:
    psu.output(False)
ap.log(rows, "rows in", path)
''',

    "Recipe - watchdog: stop a sweep when the current is too high": r'''import ampersift as ap

LIMIT_A = 0.15

psu = ap.add_device("psu", simulated=True, connect=True)         # the simulated load is 20 ohm: 5 V draws 0.25 A
psu.output(True)
run = ap.sweep.run(psu, "1V 0.5s, ramp 5V 4s", wait=False)
try:
    while not run.done:
        amps = psu.current()
        if amps is not None and amps > LIMIT_A:
            run.stop()
            psu.output(False)
            ap.annotate(f"stopped: {amps * 1e3:.0f} mA above {LIMIT_A * 1e3:.0f} mA at {run.value} V", source=psu, color="#ff5d73")
            ap.log(f"tripped at {run.value} V, {amps * 1e3:.0f} mA")
            break
        ap.sleep(0.1)
    else:
        ap.log("the sweep finished without tripping")
finally:
    psu.output(False)
''',

    "Recipe - capture the scope when the current spikes": r'''import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True, reuse=True)
current = ap.signal("load current", "A")         # stands for any channel - ap.channel("PPK A · I") for a PPK2
current.set(0.01)

# a rule that works by itself (Tools > Capture on event shows it): above 50 mA, take a frame of the scope, save it, mark the timeline
ap.captures.add("current spike", channel=current, above=0.05, scope=scope, folder="captures-demo", holdoff=1.0)
ap.sleep(0.3)                                    # it looks at what happens from now on
current.set(0.2)                                 # the spike
done = ap.captures.wait(timeout=15)
ap.log(done["name"], done["state"], "-", len(done["files"]), "file:", done["files"][0], "- marker", done["marker"])
ap.log(done["cause"])
ap.captures.remove("current spike")
''',

    "Recipe - profiles: save the sources, change them, load them back": r'''import ampersift as ap

ap.add_device("psu", name="Bench PSU", simulated=True)
ap.add_device("scope", name="Bench scope", simulated=True)
ap.profiles.save("script demo")                # the sources and the UART rules, under a name (Acquisition > Profiles)
ap.log("saved profiles:", ap.profiles.names())

ap.devices()[0].remove()
ap.add_device("meter", name="Something else", simulated=True)
ap.log("now:", [d.name for d in ap.devices()])

made = ap.profiles.load("script demo")         # replaces the sources by the saved ones; connects nothing
ap.log("loaded:", made, "->", [d.name for d in ap.devices()])
ap.connect_all(wait=True)
ap.log("connected:", [d.state for d in ap.devices()])
ap.profiles.delete("script demo")
''',

    "Recipe - self-test: one call on every kind of device": r'''import ampersift as ap

checks = {
    "ppk2": lambda d: d.stats(seconds=0.5) is not None,
    "otii": lambda d: d.current() is not None,
    "uart": lambda d: d.wait_for("wake", timeout=5).text,
    "meter": lambda d: isinstance(d.measure(timeout=5), float),
    "psu": lambda d: d.set_voltage(1.0) == 1.0,
    "attenuator": lambda d: d.set(1, 10) == 10.0,
    "chamber": lambda d: d.temperature() is not None,
    "scope": lambda d: d.wait_frame(timeout=5).n > 0,
}
failed = 0
for kind, check in checks.items():
    dev = ap.add_device(kind, simulated=True)             # not connected: the calls connect it (auto-connect)
    try:
        if kind == "ppk2":
            dev.connect()
            ap.sleep(0.7)
        if kind == "scope":
            dev.run()
        ok = bool(check(dev))
    except (ap.DeviceError, TimeoutError) as exc:
        ok = False
        ap.log(f"{kind}: {exc}", level="error")
    failed += not ok
    ap.log(f"{kind:<11} {'PASS' if ok else 'FAIL'}")
ap.log("all passed" if not failed else f"{failed} failed")
''',

    "Recipe - the scope frame and the current at the same moment": r'''import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
ppk = ap.add_device("ppk2", simulated=True, connect=True)
scope.set(timebase_s=2e-3)
scope.run()
ap.sleep(1.5)

frame = scope.wait_frame(timeout=5)
t = frame.t_ns / 1e9                           # the session time of the trigger point: the same clock as the PPK2's samples
span = frame.n / frame.sample_rate
s = ppk.stats(t0=t - span / 2, t1=t + span / 2)
scope.stop()
ap.log(f"the frame is at {t:.3f} s and lasts {span * 1e3:.1f} ms")
ap.log(f"over that time the PPK2 averaged {s['mean'] * 1e6:.1f} uA (max {s['max'] * 1e3:.2f} mA)" if s else "the PPK2 has no samples there")
''',

    "Recipe - a CI check: limits on the current, a JUnit report": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
ap.sleep(6)

# every check is a case; the file is what a CI system reads (python -m app --run this.py --report result.xml writes the same at the end)
st = ap.power.states(ppk, seconds=5, voltage=3.3)
sleep_ua = st["states"][0]["mean"] * 1e6
ap.report.metric("sleep current", sleep_ua, "uA")
ap.report.case("sleep current below 10 uA", sleep_ua < 10, f"it sleeps at {sleep_ua:.1f} uA", suite="power")

cyc = ap.power.cycle(ppk, seconds=5)
if cyc and cyc["n"] >= 3:
    ap.report.metric("wake-up interval", cyc["period"], "s")
    ap.report.case("wakes about once a second", abs(cyc["period"] - 1.0) < 0.3, f"the interval is {cyc['period']:.2f} s", suite="power")
else:
    ap.report.case("wakes about once a second", None, "too few wake-ups in the window", suite="power")     # None = skipped

ap.log(ap.report.summary())
ap.log("report:", ap.report.write("reports/ci.xml"))                      # JUnit XML; "reports/ci.json" for JSON
''',

    "Recipe - publish the numbers to Prometheus and MQTT": r'''import urllib.request

import ampersift as ap

ap.add_device("ppk2", simulated=True, connect=True)
ap.add_device("scope", simulated=True, connect=True)
ap.sleep(1.5)

# Prometheus scrapes this address; the publisher belongs to the application, not to the script, and goes on until ap.publish.stop()
info = ap.publish.prometheus(port=0)                                   # 0 = any free port; use 9109 and a token on a network
ap.log("metrics at", info["url"])
body = urllib.request.urlopen(info["url"], timeout=10).read().decode()
for line in body.splitlines():
    if line.startswith(("ampersift_device_up", "ampersift_channel_value")):
        ap.log(line)

# the same numbers (and every event and finished capture) to an MQTT broker - Node-RED, Home Assistant, Mosquitto:
# ap.publish.mqtt("mqtt://broker.lan", topic="lab/bench1", interval=2, retain=True, username="rig", password="...")

ap.publish.stop()
''',

    "Recipe - write a report of a measurement": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
uart = ap.add_device("uart", simulated=True, connect=True)
ap.sleep(4.2)

s = ppk.stats(seconds=4)
peaks = ppk.peaks(threshold=2e-3, seconds=4)
wakes = [ln for ln in uart.lines() if "wake #" in ln.text]

report = ap.resolve_path("reports/measurement.md")
report.parent.mkdir(parents=True, exist_ok=True)
report.write_text(
    f"# Measurement of {ppk.name}\n\n"
    f"* window: {s['duration']:.2f} s, {s['samples']:,} samples\n"
    f"* mean current: {s['mean'] * 1e6:.1f} uA, maximum {s['max'] * 1e3:.2f} mA\n"
    f"* charge: {s['charge'] * 1e6:.1f} uC\n"
    f"* wake-ups above 2 mA: {len(peaks)} (the firmware logged {len(wakes)})\n\n"
    + "| t (s) | peak (mA) | duration (ms) |\n|---|---|---|\n"
    + "".join(f"| {p['t']:.3f} | {p['peak'] * 1e3:.2f} | {p['duration'] * 1e3:.1f} |\n" for p in peaks),
    encoding="utf-8")
ap.log("report written to", report)
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW: frozenset = frozenset()
