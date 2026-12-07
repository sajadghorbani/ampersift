"""Examples: recording, markers, annotations and events."""
from __future__ import annotations

EXAMPLES = {
    "Record - markers, UART, statistics, export": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
uart = ap.add_device("uart", simulated=True, connect=True)

folder = ap.recording.start("scripted")
ap.marker("start")
line = uart.wait_for("wake", timeout=10)             # the firmware says it woke up
ap.annotate(f"first wake: {line.text}", source=ppk)
ap.sleep(2)

stats = ppk.stats(seconds=2)
ap.log(f"mean {stats['mean'] * 1e6:.1f} uA, charge {stats['charge'] * 1e6:.1f} uC over {stats['duration']:.1f} s")
ap.recording.stop()

out = ap.recording.folder() / "ppk_last_2s.csv"
rows = ap.export.csv(ppk, out, seconds=2, mode="envelope")
ap.log(f"recorded to {folder.name}; {rows} rows written to {out.name}")
''',

    "Record - while a supply is on": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
ppk = ap.add_device("ppk2", simulated=True, connect=True)

folder = None
try:
    psu.set_voltage(3.3)
    folder = ap.recording.start("supply_on")           # sources connected later join a recording; here everything runs
    psu.output(True)
    ap.marker("output on", source=psu)
    ap.sleep(2)
finally:
    psu.output(False)
    ap.marker("output off", source=psu)
    ap.recording.stop()                                # also on Stop or an error: the recording is closed properly

ap.log("recorded to", folder, "-", ap.recording.state())
ap.log("what it holds:", ap.recording.stats().get("samples"), "samples,", len(ap.events("marker")), "markers")
''',

    "Record - open the recording again and read it": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
folder = ap.recording.start("to_read_back")
ap.marker("a marker in the recording")
ap.sleep(2)
ap.recording.stop()

rec = ap.recording.open(folder)                        # a session next to the live one
ap.log("opened", rec.name, "as session", rec.id)
for ch in ap.channels(session=rec.id):
    s = ch.stats(1.5)
    ap.log(f"  {ch.label}: mean {s['mean'] * 1e6:.1f} uA over the last 1.5 s of the recording")
ap.log("its events:", [e.label for e in ap.events("marker", session=rec.id)])
ap.recording.close(rec)
''',

    "Record - pause and resume": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
ap.recording.start("pausing")
ap.log("state:", ap.recording.state())

ap.sleep(1)                                            # 1 s recorded
ap.recording.pause()                                   # acquisition goes on, the paused time is left out
ap.sleep(1)
ap.log("state:", ap.recording.state(), "(this second is not recorded)")

ap.recording.resume()
ap.sleep(1)                                            # 1 s recorded
folder = ap.recording.stop()
ap.log("state:", ap.recording.state(), "- saved to", folder.name)
ap.log(f"{ap.recording.stats().get('samples'):,} samples were recorded: about 2 s of the 3 s the script ran")
''',

    "Record - export a window as a new recording": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
ap.sleep(3)

t1 = ap.now()
t0 = t1 - 2.0
folder = ap.export.window_recording(t0, t1, name="last_two_seconds")    # into the recordings folder
ap.log("window", f"{t0:.2f} .. {t1:.2f} s saved as", folder.name)

rec = ap.recording.open(folder)
ap.log("opens again as", rec.name, "with", [c.label for c in ap.channels(session=rec.id)])
ap.recording.close(rec)
''',

    "Record - list the recordings folder": r'''import ampersift as ap

ap.add_device("ppk2", simulated=True, connect=True)
ap.recording.start("listing_demo")
ap.sleep(1)
ap.recording.stop()

ap.log("recordings folder:", ap.recording.folder())
for path in ap.recording.list_recordings():
    size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    ap.log(f"  {path.name:<40} {size / 1e6:8.2f} MB")
''',

    "Events - markers, annotations, filters and waiting": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True)
ap.sleep(0.5)

t0 = ap.now()
ap.marker("first marker")
ap.annotate("a note on the current chart", source=ppk)
ap.annotate("a note one second later", t=t0 + 1.0, y=1e-3)
ap.sleep(0.5)

for e in ap.events(["marker", "annotation"]):
    ap.log(f"{e.t - t0:6.2f} s  {e.kind:<11} {e.label}")
ap.log("only annotations after the first half second:", [e.label for e in ap.events("annotation", since=t0 + 0.5)])

import threading
threading.Timer(0.5, lambda: ap.marker("from a timer")).start()      # something that happens while we wait
ev = ap.wait_event("timer", kinds="marker", timeout=5)
ap.log("waited for", repr(ev.label), "- delete it again:", ap.remove_event(ev))
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW: frozenset = frozenset()
