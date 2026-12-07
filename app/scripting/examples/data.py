"""Examples: channels and data - reading numbers, windows as numpy arrays, statistics, exports."""
from __future__ import annotations

EXAMPLES = {
    "Channels - every number the application has": r'''import ampersift as ap

ap.add_device("ppk2", simulated=True, connect=True)
ap.add_device("meter", simulated=True, connect=True)
ap.sleep(1)

for ch in ap.channels():
    s = ch.stats(1)
    if s:
        ap.log(f"{ch.label:<24} mean {s['mean']:.6g} {ch.unit}   min {s['min']:.6g}   max {s['max']:.6g}")
''',

    "Channels - a window as a numpy array": r'''import numpy as np
import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
ap.sleep(2.2)

current = ap.channel(ppk, "I")                 # also ap.channel("Sim PPK2 · I") by its label
t, i = current.window(2.0, max_points=2000)    # seconds relative to now (-2 .. 0), amperes (a PPK2: the mean per column)
ap.log(f"{len(t)} points from {t[0]:.2f} to {t[-1]:.2f} s")
ap.log(f"mean {i.mean() * 1e6:.1f} uA, median {np.median(i) * 1e6:.1f} uA, 99th percentile {np.percentile(i, 99) * 1e3:.2f} mA")
ap.log(f"time above 1 mA: {(i > 1e-3).mean() * 100:.1f} % of the window")
''',

    "Channels - an ASCII chart of the current": r'''import numpy as np
import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
ap.sleep(3.2)

_, i = ap.channel(ppk, "I").window(3.0, max_points=240)
columns = np.array_split(i, 60)                # 60 characters wide: the largest value of each slice
peaks = np.array([c.max() for c in columns])
bars = " ▁▂▃▄▅▆▇█"
scaled = (peaks / peaks.max() * (len(bars) - 1)).astype(int)
ap.log("".join(bars[k] for k in scaled), f"  (3 s, full height {peaks.max() * 1e3:.1f} mA)")
''',

    "Channels - a table of the statistics of everything": r'''import ampersift as ap

ap.add_device("ppk2", simulated=True, connect=True)
ap.add_device("psu", simulated=True, connect=True)
ap.add_device("meter", simulated=True, connect=True)
ap.add_device("chamber", simulated=True, connect=True)
ap.sleep(1.5)

PREFIXES = ((1e-6, "u"), (1e-3, "m"), (1.0, ""), (1e3, "k"))


def si(value, unit):                           # 0.0123 A -> "12.3 mA"
    if value == 0:
        return f"{0:8.3f} {unit}"
    for scale, prefix in reversed(PREFIXES):
        if abs(value) >= scale or scale == 1e-6:
            return f"{value / scale:8.3f} {prefix}{unit}"


ap.log(f"{'channel':<26}{'mean':>14}{'min':>14}{'max':>14}")
for ch in ap.channels():
    s = ch.stats(1)
    if s:
        ap.log(f"{ch.label:<26}{si(s['mean'], ch.unit):>14}{si(s['min'], ch.unit):>14}{si(s['max'], ch.unit):>14}")
''',

    "Channels - wait until a reading passes a value": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
voltage = ap.channel(psu, "V")                 # what the supply measures at its output
psu.set_voltage(3.3)
psu.output(True)
try:
    # Channel.wait(condition) returns the first value for which the condition is true (TimeoutError after the timeout)
    value = voltage.wait(lambda v: v > 3.0, timeout=5)
    ap.log(f"the output reached {value:.3f} V")
finally:
    psu.output(False)
    ap.log("it fell back to", f"{voltage.wait(lambda v: v < 0.5, timeout=5):.3f} V")
''',

    "Channels - a rolling average of a reading": r'''import collections
import ampersift as ap

meter = ap.add_device("meter", simulated=True, connect=True)
window = collections.deque(maxlen=5)

for n in range(12):
    window.append(meter.measure(timeout=5))
    ap.log(f"{n:2d}  reading {window[-1]:.5f}   average of the last {len(window)}: {sum(window) / len(window):.5f}")
    ap.sleep(0.1)
''',

    "Export - several sources to CSV files": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
meter = ap.add_device("meter", simulated=True, connect=True)
psu = ap.add_device("psu", simulated=True, connect=True)
uart = ap.add_device("uart", simulated=True, connect=True)
scope = ap.add_device("scope", simulated=True, connect=True)
scope.run()
scope.wait_frame(timeout=5)
ap.sleep(2)
ap.marker("end of the measurement")

folder = "export"                              # relative: next to the saved script, else <config dir>/scripts
jobs = [
    ("ppk2 current, envelope", lambda: ap.export.csv(ppk, f"{folder}/ppk.csv", seconds=2, mode="envelope")),
    ("multimeter", lambda: ap.export.csv(meter, f"{folder}/meter.csv", seconds=2)),
    ("supply V / I / P", lambda: ap.export.csv(psu, f"{folder}/psu.csv", seconds=2)),
    ("uart log", lambda: ap.export.csv(uart, f"{folder}/uart.csv")),
    ("scope frame", lambda: ap.export.csv(scope, f"{folder}/scope.csv")),
    ("markers", lambda: ap.export.events_csv(f"{folder}/events.csv")),
]
for name, job in jobs:
    ap.log(f"{name:<24} {job():>8,} rows")
scope.stop()
''',

    "Export - results as JSON": r'''import json
import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
ap.sleep(3.2)

s = ppk.stats(seconds=3)
peaks = ppk.peaks(threshold=2e-3, seconds=3)
path = ap.export.analysis(
    "results/measurement.json",                # numbers, lists, dicts and numpy values are all fine
    device=ppk.name, window_s=s["duration"], mean_a=s["mean"], max_a=s["max"], charge_c=s["charge"],
    wakeups=[{"t": p["t"], "peak_a": p["peak"], "charge_c": p["charge"]} for p in peaks],
)
back = json.loads(path.read_text(encoding="utf-8"))
ap.log("wrote", path.name, "with", sorted(back), "and", len(back["wakeups"]), "wake-ups")
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW: frozenset = frozenset()
