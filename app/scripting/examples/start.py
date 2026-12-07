"""Examples: getting started."""
from __future__ import annotations

EXAMPLES = {
    "Hello - list the devices": r'''import ampersift as ap

ap.log("Ampersift scripting API", ap.API_VERSION)
for d in ap.devices():
    ap.log(f"{d.name:<16} {d.kind_label:<16} {d.state}")
if not ap.devices():
    ap.log("No devices yet - add one in the sidebar, or run the other examples (they add simulated ones).")
''',

    "One simulated device of every kind": r'''import ampersift as ap

# simulated=True makes a device that needs no hardware; every kind has one.
for kind in ("ppk2", "otii", "uart", "meter", "psu", "attenuator", "chamber", "scope"):
    dev = ap.add_device(kind, simulated=True, connect=True)
    ap.log(f"{dev.name:<14} {dev.kind_label:<16} {dev.state}")

ap.log(len(ap.devices()), "devices, channels:", ", ".join(c.label for c in ap.channels()))
''',

    "Logging, session time and waiting": r'''import ampersift as ap

t0 = ap.now()                                  # seconds on the session timeline (the charts' clock)
ap.log("the session is", f"{t0:.1f} s old")
ap.sleep(0.5)                                  # Stop ends a sleep at once
ap.log("slept", f"{ap.now() - t0:.2f} s")

# wait_until calls a function until it returns something true
checks = []
ap.wait_until(lambda: checks.append(1) or len(checks) >= 5, timeout=2, interval=0.1)
ap.log("the condition was true at check", len(checks))

# ... and gives up after the timeout: False, or an exception with raise_on_timeout
try:
    ap.wait_until(lambda: False, timeout=0.3, raise_on_timeout=True, what="something that never happens")
except TimeoutError as exc:
    ap.log("timed out:", exc, level="warning")

ap.log("a warning goes to the error stream (red)", level="warning")
ap.status("Hello from a script")               # the application's status message
''',

    "Errors - refusals, what to catch, cleanup": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)

# A device refuses what it cannot do: DeviceError says why (and what to try).
try:
    psu.set_voltage(99)
except ap.DeviceError as exc:
    ap.log("refused:", exc.message, "| hint:", exc.hint or "-", level="warning")

# A mistake in the call itself is a ScriptError.
try:
    ap.device("no such device")
except ap.ScriptError as exc:
    ap.log("not found:", exc, level="warning")

# What must happen even when something fails goes in finally (it runs on Stop too).
try:
    psu.set_voltage(3.3)
    psu.output(True)
    ap.sleep(0.5)
    raise RuntimeError("something went wrong in the measurement")
except RuntimeError as exc:
    ap.log("caught:", exc, level="error")
finally:
    psu.output(False)
    ap.log("the supply output was switched off")
''',

    "Connections - automatic, explicit and strict": r'''import ampersift as ap

# Added but not connected - like a device in the sidebar that you have not connected yet.
scope = ap.add_device("scope", name="Sim USBscope50", simulated=True, model="usbscope50")
psu = ap.add_device("psu", simulated=True)
ap.log("states:", scope.state, psu.state)

# Saved settings do not connect; a command does (auto-connect is on by default).
scope.channel_settings("CH1", range_v=6.0)
scope.trigger(source="CH1", edge="rise", level=1.0, sweep="normal")
ap.log("after trigger():", scope.state)
scope.single()
ap.log("after single():", scope.state)
ap.log("frame:", scope.wait_frame(timeout=5).n, "points")

# Strict: switch auto-connect off and connect yourself (connect(), ap.connect_all(), add_device(connect=True)).
ap.auto_connect(False)
try:
    psu.set_voltage(3.3)
except ap.DeviceError as exc:
    ap.log("refused:", exc, level="warning")
psu.connect()
psu.set_voltage(3.3)
ap.sleep(0.5)
ap.log("supply", psu.state, "- set to", psu.status().get("vset"), "V")
''',

    "Threads - watch a value while the script works": r'''import threading
import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
psu.output(True)
done = threading.Event()
seen = []


def watch():                     # a thread from ap.thread belongs to the script: its output and Stop reach it
    while not done.is_set():
        seen.append(psu.voltage())
        ap.sleep(0.2)


watcher = ap.thread(watch)
for volts in (1.0, 2.0, 3.0):
    psu.set_voltage(volts)
    ap.sleep(0.8)
done.set()
watcher.join()
psu.output(False)
ap.log(len(seen), "readings taken in the background; the last:", f"{seen[-1]:.2f} V")
''',

    "Files - write results and read them back": r'''import csv
import json
import ampersift as ap

meter = ap.add_device("meter", simulated=True, connect=True)
values = [meter.measure(timeout=5) for _ in range(5)]

# ap.export.analysis writes a JSON file (the folders are made, the console says where) and returns the path.
path = ap.export.analysis("results/summary.json", n=len(values), mean=sum(values) / len(values), values=values)
ap.log("read back:", json.loads(path.read_text(encoding="utf-8"))["n"], "values from", path.name)

# For files of your own, ap.resolve_path is the place a relative path means to ampersift: next to the saved
# script, else <config dir>/scripts. (Python's own open("x") would use the working directory.)
csv_path = ap.resolve_path("results/values.csv")
csv_path.parent.mkdir(parents=True, exist_ok=True)
with open(csv_path, "w", newline="", encoding="utf-8") as fh:
    writer = csv.writer(fh)
    writer.writerow(["index", "value"])
    writer.writerows(enumerate(values))
ap.log("wrote", csv_path)
''',

    "Raw access - the context, the manager, the GUI thread": r'''import ampersift as ap

ap.add_device("psu", simulated=True, connect=True)
ctx = ap.context()                 # the application's context: sessions, settings, the sync bus
mgr = ap.manager()                 # the SourceManager every facade call is built on

ap.log("sources:", ", ".join(s.name for s in mgr.specs.values()))
ap.log("live session clock:", f"{ctx.live.clock.now() / 1e9:.2f} s")
for source_id, snap in mgr.snapshot().items():
    ap.log(source_id, snap.state.value, "samples:", snap.samples_total)

# Qt objects belong to the GUI thread: call_gui runs a function there and returns its result.
ap.log("recording state:", ap.call_gui(ctx.recording_state))
''',

    "Stopping - a loop that ends when you press Stop": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
try:
    while True:                          # Stop raises ap.ScriptStopped at the next ampersift call, sleep() or wait_until()
        ap.log(f"{ppk.current() * 1e6:.1f} uA")
        ap.sleep(0.5)
finally:                                 # runs on Stop too, and may still use ampersift
    ap.log("stopped - tidying up")
    ppk.disconnect()
''',
}

UNTIL_STOPPED = frozenset({"Stopping - a loop that ends when you press Stop"})
NEEDS_WINDOW: frozenset = frozenset()
