"""Examples: UART logs - waiting for lines, counting, event rules, timing, export. (The application only listens to a UART.)"""
from __future__ import annotations

EXAMPLES = {
    "UART - wait for a line and time it": r'''import ampersift as ap

have = ap.devices("uart")
uart = have[0] if have else ap.add_device("uart", simulated=True)
uart.connect()

t0 = ap.now()
line = uart.wait_for("wake", timeout=10)       # a line that arrives from now on
ap.log(f"{line.text!r} came {line.t - t0:.2f} s after the call (the line's own time: {line.t:.3f} s)")
''',

    "UART - count the wake-ups in four seconds": r'''import ampersift as ap

have = ap.devices("uart")
uart = have[0] if have else ap.add_device("uart", simulated=True)
uart.connect()

mark = uart.mark()                             # a position in the log: read only what comes after
ap.sleep(4)
lines = uart.lines(since=mark)
wakes = [ln for ln in lines if "wake #" in ln.text]
ap.log(len(lines), "lines in 4 s,", len(wakes), "of them wake-ups")
if len(wakes) > 1:
    ap.log(f"mean interval {(wakes[-1].t - wakes[0].t) / (len(wakes) - 1):.2f} s")
''',

    "UART - tail the log and count the levels": r'''import re
import ampersift as ap

have = ap.devices("uart")
uart = have[0] if have else ap.add_device("uart", simulated=True)
uart.connect()
ap.sleep(3)

ap.log("the last lines:")
for text in uart.tail(6):
    ap.log("   ", text)

levels = {}
for ln in uart.lines():
    m = re.match(r"<(\w+)>", ln.text)          # Zephyr-style <inf> / <dbg> / <wrn> / <err> prefix
    if m:
        levels[m.group(1)] = levels.get(m.group(1), 0) + 1
ap.log("lines per level:", levels)
''',

    "UART - event rules turn lines into events": r'''import ampersift as ap

uart = ap.add_device("uart", simulated=True)
ap.rules.add("wake-up", r"wake #\d+", regex=True, source=uart, color="#35d07f")    # the rules of Tools > UART event rules
uart.connect()
try:
    ev = ap.wait_event("wake-up", kinds="pattern", timeout=10)
    ap.log(f"first event: {ev.label!r} at {ev.t:.3f} s from {ap.device(ev.source).name}")
    ap.sleep(2.5)
    hits = ap.events("pattern")
    ap.log(len(hits), "pattern events so far:", ", ".join(f"{e.t:.2f}" for e in hits))
finally:
    ap.rules.clear()                           # leave the application's rules as they were
''',

    "UART - parse the log yourself": r'''import re
import ampersift as ap

uart = ap.add_device("uart", simulated=True, connect=True)
ap.sleep(4)

# Lines like "<inf> APP: wake #3": pull the cycle number out and look at the gaps between cycles.
cycles = []
for ln in uart.lines():
    m = re.search(r"wake #(\d+)", ln.text)
    if m:
        cycles.append((int(m.group(1)), ln.t))
for (n1, t1), (n2, t2) in zip(cycles, cycles[1:]):
    ap.log(f"cycle {n1} -> {n2}: {t2 - t1:.3f} s")

# Numbers a firmware prints as key=value / JSON / CSV are found for you; the simulated one prints none.
ap.log("fields found in the lines:", uart.fields() or "none")
''',

    "UART - how long is the device awake?": r'''import re
import ampersift as ap

uart = ap.add_device("uart", simulated=True, connect=True)
ap.sleep(4)

awake_since, spans = None, []
for ln in uart.lines():
    if re.search(r"APP: wake", ln.text):
        awake_since = ln.t
    elif "APP: sleep" in ln.text and awake_since is not None:
        spans.append(ln.t - awake_since)       # wake line -> the next sleep line
        awake_since = None
if spans:
    ap.log(f"{len(spans)} awake periods: " + ", ".join(f"{s * 1e3:.0f} ms" for s in spans))
    ap.log(f"mean {sum(spans) / len(spans) * 1e3:.0f} ms, longest {max(spans) * 1e3:.0f} ms")
''',

    "UART - export the log to a CSV file": r'''import ampersift as ap

uart = ap.add_device("uart", simulated=True, connect=True)
ap.sleep(3)

rows = ap.export.log("logs/uart.csv", uart)    # next to the saved script, else <config dir>/scripts; folders are made
path = ap.resolve_path("logs/uart.csv")
ap.log(rows, "lines written; the first lines of the file:")
for line in path.read_text(encoding="utf-8").splitlines()[:4]:
    ap.log("   ", line)
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW: frozenset = frozenset()
