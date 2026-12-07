"""Examples: the window - tabs, cards, layouts, pictures. (They need the application window: they run from the Scripts tab.)"""
from __future__ import annotations

EXAMPLES = {
    "Workspace - open tabs, add a card, take a picture": r'''import tempfile
import ampersift as ap

ap.workspace.open_tab("sweep")
card = ap.workspace.add_panel("w_gauge", title="Gauge from a script")
ap.log("tabs:", ", ".join(ap.workspace.tabs()))

picture = ap.workspace.screenshot(tempfile.gettempdir() + "/ampersift_script.png", panel=card)
ap.log("picture:", picture)
ap.workspace.remove_panel(card)
''',

    "Workspace - a dashboard for one device": r'''import ampersift as ap

TAB = "PSU dashboard"                          # a tab name (made the first time, found again at every run) or "" for the tab this script is in

psu = ap.add_device("psu", name="Bench PSU", simulated=True, connect=True, reuse=True)                  # reuse=True: the device of that name if there is one, so a second run adds no second PSU
psu.set_voltage(3.3)
psu.output(True)

start = ap.workspace.current_tab()
tab = ap.workspace.tab(TAB)
volts = ap.channel(psu, "V")
amps = ap.channel(psu, "I")
# the options of a card are what its menu saves: keys (channels), window_s, options, title. panel() reuses the card of that title
# that the tab already has (run the script again: the cards are updated, not added once more); add_panel() always adds one.
ap.workspace.panel("w_readout", tab=tab, title="Output voltage", keys=[volts.key])
ap.workspace.panel("w_gauge", tab=tab, title="Current", keys=[amps.key], window_s=30)
ap.workspace.panel("w_plot", tab=tab, title="V and I", keys=[volts.key, amps.key], window_s=30)
ap.workspace.panel("w_live", tab=tab, title="All readings", keys=[c.key for c in psu.channels()])

for card in ap.workspace.panels(tab):
    ap.log(f"{card.id:<18} {card.type:<10} {card.title}")
ap.sleep(2)
ap.workspace.select_tab(start)                 # back to this tab; the dashboard stays
ap.log(f"the cards are in the {tab!r} tab")
''',

    "Workspace - save the layout, then delete it": r'''import ampersift as ap

ap.workspace.new_tab("Scratch", "empty")
ap.workspace.add_panel("w_readout", tab="Scratch", title="A card")

ap.workspace.save_layout("saved from a script")        # View > Workspaces > Load workspace
ap.log("saved layouts:", ap.workspace.layouts())

ap.workspace.close_tab("Scratch")
ap.workspace.delete_layout("saved from a script")
ap.log("after delete:", ap.workspace.layouts())
# ap.workspace.load_layout(name) replaces every tab - this Scripts tab too, which stops the script: do it last.
''',

    "Workspace - a picture of every tab": r'''import ampersift as ap

start = ap.workspace.current_tab()
ap.log("tabs:", ap.workspace.tabs())
for name in ap.workspace.tabs():
    ap.workspace.select_tab(name)
    ap.sleep(0.3)                              # let the tab draw
    safe = "".join(c if c.isalnum() else "_" for c in name)
    path = ap.workspace.screenshot(f"tabs/{safe}.png", tab=name)      # next to the saved script, else <config dir>/scripts
    ap.log(f"{name:<20} -> {path.name} ({path.stat().st_size / 1e3:.0f} kB)")
ap.workspace.select_tab(start)
''',

    "Workspace - pause the displays, change what they show": r'''import ampersift as ap

ppk = ap.add_device("ppk2", simulated=True, connect=True, reuse=True)
ap.sleep(1)

ap.workspace.live_window(30)                   # how many seconds the live displays show
ap.workspace.focus(ppk)                        # the cards that follow the sidebar's selection follow this device
ap.workspace.pause_display(True)               # the displays freeze; acquisition and recording go on
ap.log("displays paused; the PPK2 is still measuring:", f"{ppk.current() * 1e6:.1f} uA")
ap.sleep(1.5)
ap.workspace.pause_display(False)
ap.workspace.downsample(1)                     # 1 = automatic (one column per pixel)
ap.status("Displays live again")
''',

    "Oscilloscope - the live display of a scope in its tab": r'''import ampersift as ap

SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "USBscope50" ...

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.set(timebase_s=2e-3)
scope.run()

start = ap.workspace.current_tab()
tab = ap.workspace.open_tab("scope", scope.id)           # the Oscilloscope tab of this device: waveform, cursors, measurements, FFT
ap.log("opened the tab", repr(tab))
ap.sleep(1.5)
ap.log("picture:", ap.workspace.screenshot("scope/live_display.png", tab=tab))
ap.workspace.select_tab(start)
scope.stop()
''',

    "Plot - a captured frame in a plot card": r'''import ampersift as ap

TAB = ""                                       # a tab name (made the first time, found again at every run) or "" for the tab this script is in
SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "USBscope50" ...

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.set(timebase_s=2e-3)
scope.run()
frame = scope.wait_frame(timeout=5)
scope.stop()

# A Script Plot card draws what the script gives it: here every channel of the frame against time from the trigger point.
# plot() reuses the card of that title the tab already has (emptied), so running the script again does not add one more.
plot = ap.workspace.plot("Scope capture", tab=ap.workspace.tab(TAB))
plot.frame(frame)
m = scope.measure("CH1", ["freq", "pk2pk"], frame=frame)
plot.labels(title=f"CH1 {m['freq']:.0f} Hz, {m['pk2pk']:.2f} Vpp")      # the card's title
ap.log("traces:", plot.traces())
ap.log("picture of the card:", plot.screenshot("plots/scope_capture.png"))
''',

    "Plot - a live scope display from a loop": r'''import ampersift as ap

TAB = ""                                       # a tab name (made the first time, found again at every run) or "" for the tab this script is in
SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "USBscope50" ...

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.set(timebase_s=2e-3)
scope.trigger(source="CH1", edge="rise", level=1.5, sweep="auto")
scope.run()

plot = ap.workspace.plot("Live scope", tab=ap.workspace.tab(TAB), x_label="time from the trigger (ms)", y_label="volts")
try:
    for n in range(20):                          # about six seconds; Stop ends it sooner
        frame = scope.wait_frame(timeout=5)
        plot.frame(frame)                        # every channel of the frame; drawing a trace again replaces it
        plot.labels(title=f"frame {frame.seq}: {scope.measure('CH1', ['freq'], frame=frame)['freq']:.0f} Hz")
        ap.sleep(0.3)
finally:
    scope.stop()
ap.log("last frame drawn:", frame.seq)
''',

    "Plot - the spectrum of a capture on log axes": r'''import numpy as np
import ampersift as ap

TAB = ""                                       # a tab name (made the first time, found again at every run) or "" for the tab this script is in
SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "USBscope50" ...

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.set(timebase_s=5e-3)
scope.run()
frame = scope.wait_frame(timeout=5)
scope.stop()

name = "CH2" if "CH2" in frame.channels else next(iter(frame.channels))     # (a one-channel scope has no CH2)
y = frame.channels[name].astype(float)
y -= y.mean()
amplitude = np.abs(np.fft.rfft(y * np.hanning(len(y)))) / len(y) * 4        # volts, for a Hann window
freqs = np.fft.rfftfreq(len(y), 1 / frame.sample_rate)
keep = freqs > 0                                 # a log axis needs positive values

plot = ap.workspace.plot(f"Spectrum of {name}", tab=ap.workspace.tab(TAB), x_label="frequency (Hz)", y_label="amplitude (V)",
                         log_x=True, log_y=True)
plot.line(name, freqs[keep], amplitude[keep] + 1e-9)
top = int(np.argmax(amplitude))
plot.line("strongest", [freqs[top]], [amplitude[top]], width=0, symbols=True, color="#ff5d73")      # markers only
ap.log(f"strongest component: {freqs[top]:.0f} Hz, {amplitude[top]:.3f} V")
''',

    "Plot - the PPK2 current with the wake-ups marked": r'''import ampersift as ap

TAB = ""                                       # a tab name (made the first time, found again at every run) or "" for the tab this script is in

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(3.2)

now = ap.now()
t, i = ap.channel(ppk, "I").window(3.0, max_points=3000)       # seconds relative to now, amperes
peaks = ppk.peaks(threshold=2e-3, seconds=3)                   # on the session timeline

plot = ap.workspace.plot("PPK2 current", tab=ap.workspace.tab(TAB), x_label="session time (s)", y_label="current (mA)")
plot.line("current", now + t, i * 1e3)
plot.line("wake-ups", [p["t_peak"] for p in peaks], [p["peak"] * 1e3 for p in peaks], width=0, symbols=True, color="#ff5d73")
ap.log(len(peaks), "wake-ups marked; the mouse zooms and pans the card, a double-click shows everything again")
''',

    "Gauge - a scope measurement on a gauge widget": r'''import ampersift as ap

TAB = "Scope gauges"                           # a tab name (made the first time, found again at every run) or "" for the tab this script is in
SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "USBscope50" ...

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.set(timebase_s=2e-3)
scope.run()

# The widget cards show channels. A number the script computes becomes one with ap.signal: it appears in the channel menu
# of every widget card under "Script" - and a card can be given it from the script with keys=[signal.key].
swing = ap.signal("CH1 peak to peak", unit="V")
rms = ap.signal("CH1 rms", unit="V")
tab = ap.workspace.tab(TAB)
ap.workspace.panel("w_gauge", tab=tab, title="CH1 amplitude", keys=[swing.key, rms.key], window_s=30)     # (panel() reuses a card
ap.workspace.panel("w_readout", tab=tab, title="Latest", keys=[swing.key, rms.key])                       #  the tab already has)

for _ in range(12):                              # about four seconds of frames
    frame = scope.wait_frame(timeout=5)
    m = scope.measure("CH1", ["pk2pk", "rms"], frame=frame)
    swing.set(m["pk2pk"])                        # a reading now; set(value, t=...) puts it at a session time
    rms.set(m["rms"])
    ap.sleep(0.3)
scope.stop()
ap.log(f"published {swing.name}: {swing.latest():.3f} V, {rms.name}: {rms.latest():.3f} V - the cards in the {tab!r} tab show them")
''',

    "Gauge - a battery level in percent on a radial meter": r'''import ampersift as ap

TAB = "Battery level"                          # a tab name (made the first time, found again at every run) or "" for the tab this script is in
CAPACITY_MAH = 220.0
SPEEDUP = 200_000                                # the script pretends one second is 55 hours, to see the level fall

have = ap.devices("ppk2")
ppk = have[0] if have else ap.add_device("ppk2", simulated=True)
ppk.connect()
ap.sleep(0.6)

battery = ap.signal("Battery", unit="%")         # the unit % gives the gauges a fixed 0 .. 100 scale
tab = ap.workspace.tab(TAB)
ap.workspace.panel("w_radial", tab=tab, title="Battery", keys=[battery.key])
ap.workspace.panel("w_level", tab=tab, title="Battery bar", keys=[battery.key])
ap.workspace.panel("w_plot", tab=tab, title="Level over time", keys=[battery.key], window_s=30)

used_mah = 0.0
for _ in range(15):
    s = ppk.stats(seconds=0.4)
    used_mah += s["mean"] * 1e3 * 0.4 * SPEEDUP / 3600       # mA x hours drawn in the pretended time
    battery.set(max(0.0, 100.0 - 100.0 * used_mah / CAPACITY_MAH))
    ap.sleep(0.3)
ap.log(f"{used_mah:.0f} mAh of {CAPACITY_MAH:g} mAh used: the battery is at {battery.latest():.0f} %")
''',

    "Widgets - a dashboard of a scope's measurements": r'''import ampersift as ap

TAB = "Scope dashboard"                        # a tab name (made the first time, found again at every run) or "" for the tab this script is in
SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "USBscope50" ...

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.set(timebase_s=2e-3)
scope.run()
second = "CH2" if "CH2" in scope.wait_frame(timeout=5).channels else "CH1"      # (a one-channel scope has no CH2)

freq = ap.signal("CH1 frequency", unit="Hz")
swing = ap.signal("CH1 peak to peak", unit="V")
duty = ap.signal("CH1 duty cycle", unit="%")
rms = ap.signal(f"{second} rms", unit="V")

tab = ap.workspace.tab(TAB)
add = ap.workspace.panel                       # reuses the card of that title the tab already has
add("w_readout", tab=tab, title="Frequency", keys=[freq.key])
add("w_gauge", tab=tab, title="Amplitude", keys=[swing.key, rms.key], window_s=30)
add("w_radial", tab=tab, title="Duty cycle", keys=[duty.key])
add("w_plot", tab=tab, title="Frequency over time", keys=[freq.key], window_s=30)
add("w_live", tab=tab, title="All readings", keys=[s.key for s in ap.signals()])

for _ in range(12):
    frame = scope.wait_frame(timeout=5)
    m1 = scope.measure("CH1", ["freq", "pk2pk", "pos_duty"], frame=frame)
    freq.set(m1["freq"])
    swing.set(m1["pk2pk"])
    duty.set(m1["pos_duty"])
    rms.set(scope.measure(second, ["rms"], frame=frame)["rms"])
    ap.sleep(0.3)
scope.stop()
ap.log(len(ap.signals()), "signals:", ", ".join(f"{s.name} = {s.latest():.4g} {s.unit}" for s in ap.signals()))
''',

    "Real scope - live plot, gauge and readout": r'''import ampersift as ap

TAB = "Real scope"                             # a tab name (made the first time, found again at every run) or "" for the tab this script is in
SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "USBscope50" ...
FRAMES = 40                                    # how many frames to show; 0 = until you press Stop

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)     # connected when it is not
scope.set(timebase_s=2e-3)
scope.trigger(source="CH1", edge="rise", level=1.0, sweep="auto")      # auto: frames keep coming without a signal (set the level for yours)
scope.run()

tab = ap.workspace.tab(TAB)
plot = ap.workspace.plot("Scope capture", tab=tab)                     # found again (and emptied) at the next run
swing = ap.signal("CH1 peak to peak", unit="V")                        # numbers of your own become channels the widgets can show
freq = ap.signal("CH1 frequency", unit="Hz")
ap.workspace.panel("w_gauge", tab=tab, title="Peak to peak", keys=[swing.key], window_s=30)
ap.workspace.panel("w_readout", tab=tab, title="Frequency", keys=[freq.key])

shown = 0
try:
    while FRAMES == 0 or shown < FRAMES:
        frame = scope.wait_frame(timeout=5)
        plot.frame(frame)                                              # every channel of the frame against time
        m = scope.measure("CH1", ["pk2pk", "freq"], frame=frame)
        swing.set(m["pk2pk"])
        freq.set(m["freq"])
        shown += 1
finally:
    scope.stop()
ap.log(f"{shown} frames shown in the {tab!r} tab; last: {swing.latest():.3f} V peak to peak, {freq.latest():.0f} Hz")
''',

    "Eye diagram - a live eye card for a scope": r'''import ampersift as ap

TAB = "Eye diagram"                            # a tab name (made the first time, found again at every run) or "" for the tab this script is in
SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "DPO4034" ...
CHANNEL = "CH1"                                # the channel that carries the digital signal
BIT_RATE = None                                # bits per second; None = found from the edges (the clock is recovered from every frame)
SECONDS = 5                                    # how long to watch the measurements; 0 = until you press Stop

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.run()

# The Eye Diagram card follows the scope and folds every frame on the bit time; workspace.eye finds the card again at the next run.
card = ap.workspace.eye(scope, channel=CHANNEL, bit_rate=BIT_RATE, tab=ap.workspace.tab(TAB), ui=2, persistence=200)

start = ap.now()
while SECONDS == 0 or ap.now() - start < SECONDS:
    ap.sleep(1)
    m = ap.workspace.eye_metrics(card)                      # what the card measures (the card writes no numbers under the plot)
    if m:
        ap.log(f"{m['frames']:.0f} frames: {m['bit_rate']:.0f} {'Hz clock' if m['clock'] else 'bit/s'}, eye height {m['eye_height_v']:.2f} V, "
               f"width {m['eye_width_ui']:.2f} UI, jitter {m['jitter_rms_s'] * 1e6:.1f} us rms")
ap.log(f"the card stays in the {ap.workspace.current_tab()!r} tab and the scope keeps running")
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW = frozenset(EXAMPLES)
