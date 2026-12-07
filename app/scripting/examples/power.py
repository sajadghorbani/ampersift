"""Examples: PPK2 and Otii Arc - current, peaks, sleep / active, energy.

The read-only ones use the PPK2 you added in the sidebar, if there is one, and a simulated one otherwise; the ones that drive a supply
voltage always make a simulated device (change the first lines to use your own)."""
from __future__ import annotations

EXAMPLES = {
    "PPK2 - average current over three seconds": r'''import ampersift as ap

# Your PPK2 if you added one in the sidebar, else a simulated one.
have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()

ap.sleep(3.2)
s = ppk.stats(seconds=3)                       # exact statistics of the last three seconds of samples
ap.log(f"{ppk.name}: mean {s['mean'] * 1e6:.2f} uA, min {s['min'] * 1e6:.2f} uA, max {s['max'] * 1e3:.2f} mA")
ap.log(f"{s['samples']:,} samples in {s['duration']:.2f} s, charge {s['charge'] * 1e6:.1f} uC, lost {s['lost']}")
''',

    "PPK2 - find the wake-ups and the charge of each": r'''import ampersift as ap

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(4.2)

# Events where the current rises above 2 mA; events closer than 5 ms merge into one.
peaks = ppk.peaks(threshold=2e-3, seconds=4, min_gap=0.005)
ap.log(len(peaks), "wake-ups in 4 s")
for p in peaks:
    ap.log(f"t={p['t']:8.3f} s  peak {p['peak'] * 1e3:6.2f} mA  {p['duration'] * 1e3:6.1f} ms  charge {p['charge'] * 1e6:7.1f} uC")
if peaks:
    ap.log(f"the wake-ups use {sum(p['charge'] for p in peaks) * 1e6:.0f} uC in total")
''',

    "PPK2 - sleep current, active current and duty cycle": r'''import ampersift as ap

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(4.2)

result = ppk.activity(seconds=4)               # the Analysis card's sleep / active split
ap.log(f"threshold {result['threshold'] * 1e6:.1f} uA ({'automatic' if result['auto_threshold'] else 'yours'})")
for name, (value, unit) in result["summary"].items():
    ap.log(f"{name:<36} {value:10.3f} {unit}")
ap.log(len(result["periods"]), "periods, the first:", result["periods"][0]["state"] if result["periods"] else "-")
''',

    "PPK2 source mode - energy at two supply voltages": r'''import ampersift as ap

# In Source Voltage mode the PPK2 powers the device under test, so the energy is known (charge x voltage).
ppk = ap.add_device("ppk2", name="Sim PPK2 (source)", simulated=True, mode="source", source_mv=3300, connect=True)
try:
    for volts in (3.3, 2.5):
        ppk.set_voltage(volts)                 # an event on the charts; refused outside 0.8-5 V
        ap.sleep(1.5)
        s = ppk.stats(seconds=1)
        ap.log(f"{volts:.1f} V: mean {s['mean'] * 1e6:.1f} uA, energy {s['energy'] * 1e6:.1f} uJ in {s['duration']:.2f} s")
finally:
    ppk.power(False)                           # switch the supply of the device under test off
''',

    "PPK2 source mode - current at several supply voltages": r'''import ampersift as ap

ppk = ap.add_device("ppk2", name="Sim PPK2 (source)", simulated=True, mode="source", source_mv=3300, connect=True)
table = []
try:
    for volts in (3.6, 3.3, 3.0, 2.7):
        ppk.set_voltage(volts)
        ap.sleep(0.9)
        s = ppk.stats(seconds=0.8)
        table.append((volts, s["mean"], s["max"]))
finally:
    ppk.power(False)

ap.log(" supply    mean        max")
for volts, mean, peak in table:
    ap.log(f" {volts:.1f} V  {mean * 1e6:8.1f} uA  {peak * 1e3:6.2f} mA")
''',

    "PPK2 - compare two windows": r'''import ampersift as ap

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(0.5)

# Windows are t0 .. t1 on the session timeline; ap.now() is the present moment on it.
a0 = ap.now()
ap.sleep(1.5)
a1 = ap.now()
ap.marker("window A ends")
ap.sleep(0.5)
b0 = ap.now()
ap.sleep(1.5)
b1 = ap.now()

a, b = ppk.stats(t0=a0, t1=a1), ppk.stats(t0=b0, t1=b1)
ap.log(f"A: {a['mean'] * 1e6:8.1f} uA   B: {b['mean'] * 1e6:8.1f} uA   B/A = {b['mean'] / a['mean']:.2f}")
ap.log(f"charge A {a['charge'] * 1e6:.1f} uC, B {b['charge'] * 1e6:.1f} uC")
''',

    "PPK2 + UART - the charge of each wake-up cycle": r'''import ampersift as ap

# A simulated PPK2 and UART with the same scenario describe the same firmware (same seed and period).
same = {"seed": 1, "period_s": 0.8}
ppk = ap.add_device("ppk2", simulated=True, sim=same, connect=True)
uart = ap.add_device("uart", simulated=True, sim=same, connect=True)
mark = uart.mark()
ap.sleep(4.5)

wakes = [ln for ln in uart.lines(since=mark) if "wake #" in ln.text]
ap.log(len(wakes), "wake lines")
for first, second in zip(wakes, wakes[1:]):
    s = ppk.stats(t0=first.t, t1=second.t)     # from one wake line to the next
    if s:
        ap.log(f"{first.text.split(': ')[-1]:<10} {second.t - first.t:5.2f} s  mean {s['mean'] * 1e6:8.1f} uA  charge {s['charge'] * 1e6:8.1f} uC")
''',

    "PPK2 - battery life from the average current": r'''import ampersift as ap

CAPACITY_MAH = 220.0                           # a CR2032, roughly; change it
DERATING = 0.8                                 # use only part of the rated capacity

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(3.2)
mean_ma = ppk.stats(seconds=3)["mean"] * 1e3

hours = CAPACITY_MAH * DERATING / mean_ma
ap.log(f"average current {mean_ma * 1e3:.1f} uA")
ap.log(f"{CAPACITY_MAH:g} mAh x {DERATING:g} lasts {hours:,.0f} h = {hours / 24:,.0f} days = {hours / 24 / 365:.1f} years")
ap.log("(a few seconds of simulated cycles say little about a real device: measure a whole duty cycle)")
''',

    "PPK2 - power states: where the current goes": r'''import ampersift as ap

CAPACITY_MAH = 220.0                           # a CR2032, roughly; change it
SUPPLY_V = 3.0                                 # for the energies

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(4.2)

# The distinct currents of the last four seconds: the modes of the histogram of the current on a log axis, the stays in each, and what each costs.
now = ap.power.states(ppk, seconds=4, voltage=SUPPLY_V, names=["sleep", "active", "burst"])
ap.log(f"{len(now['states'])} states in {now['duration']:.1f} s, average {now['mean'] * 1e6:.1f} uA, {now['energy'] * 1e3:.2f} mJ at {SUPPLY_V:g} V")
for s in now["states"]:
    ap.log(f"{s['name']:<7}{s['mean'] * 1e3:9.3f} mA  {s['time_share'] * 100:6.2f} % of the time  {s['charge_share'] * 100:6.2f} % of the charge  "
           f"{s['visits']:3d} visits of {s['dwell_mean'] * 1e3:8.1f} ms")
ap.log("moves between states (row -> column):", now["transitions"])
life = ap.power.battery_life(now, CAPACITY_MAH, usable=0.8)
ap.log(f"{CAPACITY_MAH:g} mAh x 0.8 lasts {life['days']:,.0f} days at this average")
''',

    "PPK2 - battery runtime from a real battery model": r'''import ampersift as ap

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(6.2)

# The models of the Battery Simulation tab: the ones that come with the application and your own.
for m in ap.power.battery_models():
    ap.log(f"{m['id']}: {m['name']}, {m['capacity_mah']:g} mAh, {m['v_nominal']:g} V nominal, cut-off {m['cutoff_v']:g} V, curves at {m['temps']} degC")

# Six seconds of the device's current, and how long this battery would last under it - from its discharge curves, not just capacity over current.
load = ap.power.states(ppk, seconds=6, periods=False)
simple = ap.power.battery_life(load, 1200.0)
ap.log(f"average {load['mean'] * 1e6:.0f} uA, peaks to {max(s['max'] for s in load['states']) * 1e3:.1f} mA; capacity over current says {simple['days']:.0f} days")
for temp in (-10, 23, 45):
    r = ap.power.battery_runtime(load, "hcb-cp502440", temp=temp)
    ap.log(f"{temp:>4} degC: {r['days']:.0f} days ({r['low_days']:.0f} .. {r['high_days']:.0f}), {r['confidence']} confidence")
r = ap.power.battery_runtime(load, "hcb-cp502440", dut_min_v=2.6)
ap.log(f"a device that needs 2.6 V stops after {r['days']:.0f} days")
for why in r["reasons"]:
    ap.log("  because:", why)
''',

    "PPK2 - the duty cycle: period, jitter and the average cycle": r'''import ampersift as ap

SUPPLY_V = 3.0

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(8.2)

# A device that wakes again and again: the wake-ups are found in the power states of the last eight seconds (a run of stays above the lowest state).
c = ap.power.cycle(ppk, seconds=8, voltage=SUPPLY_V, bins=60)
iv = c["interval"]
ap.log(f"{c['n']} cycles, one every {c['period']:.3f} s: jitter {iv['jitter_pp'] * 1e3:.0f} ms peak to peak, std {iv['std'] * 1e3:.0f} ms, drift {iv['drift_ppm']:+.0f} ppm per cycle")
ap.log(f"awake {c['duty'] * 100:.2f} % of the time; average current {c['average_current'] * 1e6:.1f} uA")
ap.log(f"one cycle: {c['charge']['mean'] * 1e6:.0f} uC = {c['energy']['mean'] * 1e6:.0f} uJ (+- {c['energy']['std'] * 1e6:.0f}), peak {c['peak']['max'] * 1e3:.1f} mA")

# The average cycle: the current of every cycle laid over itself from its wake-up on (mean, and the extremes across the cycles).
prof = c["profile"]
top = max(prof["mean"])
for i in range(0, len(prof["t"]), 4):
    ap.log(f"{prof['t'][i] * 1e3:7.1f} ms  {prof['mean'][i] * 1e3:8.3f} mA  " + "#" * int(40 * prof["mean"][i] / top))
''',

    "PPK2 - what does each event cost in energy?": r'''import ampersift as ap

SUPPLY_V = 3.0

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(4.2)

# Events come from anywhere: UART lines a rule matched (ap.rules.add("tx done", "TX done")), markers, your own times. Here a marker is put
# at the start of every wake-up, found from the power states of the last four seconds.
periods = ap.power.states(ppk, seconds=4)["periods"]
for before, p in zip(periods[:-1], periods[1:]):
    if before["state"] == 0 and p["state"] >= 1:
        ap.marker("wake-up", t=p["t"], source=ppk)

# The current from the event to 50 ms after it; what the device draws anyway (its sleep floor) is taken away for the "net" figures.
r = ap.power.event_energy(ppk, label="wake-up", kinds="marker", seconds=4, post=0.05, baseline="auto", voltage=SUPPLY_V)
s = r["summary"]
ap.log(f"{s['n']} wake-ups, sleep floor {r['baseline'] * 1e6:.2f} uA")
for e in r["events"]:
    ap.log(f"  t={e['t']:8.3f} s  {e['charge'] * 1e6:8.1f} uC  {e['energy'] * 1e6:8.1f} uJ  net {e['net_energy'] * 1e6:8.1f} uJ  peak {e['peak'] * 1e3:5.2f} mA")
ap.log(f"each wake-up costs {s['net_energy']['mean'] * 1e6:.1f} uJ +- {s['net_energy']['std'] * 1e6:.1f} uJ net, {s['net_energy']['total'] * 1e6:.0f} uJ in all")
''',

    "PPK2 - what if the radio were on half as long?": r'''import ampersift as ap

CAPACITY_MAH = 220.0

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(4.2)
now = ap.power.states(ppk, seconds=4, periods=False, names=["sleep", "active", "burst"])

# Ask before you change the firmware: which state is worth shortening, and what would a cheaper one save? The time a state loses goes to sleep.
for what, kwargs in (("active state half as long", {"time": {"active": 0.5}}), ("bursts half as long", {"time": {"burst": 0.5}}),
                     ("sleep current 20 % lower", {"current": {"sleep": 0.8}}), ("active current 10 % lower", {"current": {"active": 0.9}})):
    r = ap.power.what_if(now, capacity_mah=CAPACITY_MAH, **kwargs)
    ap.log(f"{what:<28} average {r['change_pct']:+6.1f} %   battery life {r['life_change_pct']:+6.1f} %  ({r['life_before_days']:.0f} -> {r['life_after_days']:.0f} days)")

# Two measurements side by side: the same device a few seconds later stands in for "firmware B".
ap.sleep(4.2)
later = ap.power.states(ppk, seconds=4, periods=False, names=["sleep", "active", "burst"])
ap.log(ap.power.compare(now, later, capacity_mah=CAPACITY_MAH)["headline"])
''',

    "PPK2 - live current monitor until you press Stop": r'''import ampersift as ap

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(0.6)

try:
    while True:                                # Stop ends it at the next ap call
        s = ppk.stats(seconds=0.5)
        mean_ma, peak_ma = s["mean"] * 1e3, s["max"] * 1e3
        ap.log(f"mean {mean_ma:7.3f} mA  max {peak_ma:6.2f} mA  " + "#" * min(60, int(peak_ma * 6)))
        ap.sleep(0.5)
finally:
    ap.log("monitor stopped")
''',

    "PPK2 - mark every time the current is too high": r'''import ampersift as ap

LIMIT_A = 5e-3                                 # alarm above 5 mA

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()

alarms = 0
end = ap.now() + 4.5
while ap.now() < end:
    s = ppk.stats(seconds=0.25)
    if s and s["max"] > LIMIT_A:
        alarms += 1
        ap.marker(f"alarm {alarms}", source=ppk, color="#ff5d73")
        ap.annotate(f"{s['max'] * 1e3:.1f} mA", source=ppk, color="#ff5d73")
        ap.sleep(0.4)                          # do not mark the same wake-up twice
    ap.sleep(0.05)

ap.log(alarms, "alarms; the markers are on the charts and in a recording")
''',

    "Otii Arc - supply voltage and current": r'''import ampersift as ap

otii = ap.add_device("otii", simulated=True, connect=True)     # ap.otii("<name>") for your Arc
try:
    for volts in (3.3, 2.8):
        otii.set_voltage(volts)                # the Arc's output voltage; the application's events mark it
        ap.sleep(2.2)
        s = otii.stats(seconds=2)
        ap.log(f"{volts:.1f} V: mean {s['mean'] * 1e6:.1f} uA, max {s['max'] * 1e3:.2f} mA")
finally:
    otii.power(False)                          # the Arc's output off
''',
}

UNTIL_STOPPED = frozenset({"PPK2 - live current monitor until you press Stop"})
NEEDS_WINDOW: frozenset = frozenset()
