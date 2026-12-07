"""Examples: oscilloscopes - capture, measure, trigger, save, analyse with numpy.

They make a simulated scope (a 1 kHz square wave on CH1, a sine on CH2); use ap.scope("<name>") for one you added in the sidebar."""
from __future__ import annotations

EXAMPLES = {
    "Oscilloscope - capture and measure a frame": r'''import ampersift as ap

# A simulated scope; use ap.scope("<name>") instead for one you added in the sidebar.
scope = ap.add_device("scope", simulated=True, connect=True)
scope.set(timebase_s=2e-3)
scope.trigger(source="CH1", edge="rise", level=1.5, sweep="auto")
scope.run()

frame = scope.wait_frame(timeout=5)
ap.log(f"{frame.sample_rate:g} Sa/s, {frame.n} points, triggered: {frame.triggered}")
for kind, value in scope.measure("CH1", ["freq", "pk2pk", "mean"], frame=frame).items():
    ap.log(f"CH1 {kind} = {value:.4g}")

scope.stop()
''',

    "USBscope50 - reference output and trigger": r'''import ampersift as ap

scope = ap.add_device("scope", name="Sim USBscope50", simulated=True, model="usbscope50", connect=True)
scope.channel_settings("CH1", range_v=6.0)
scope.reference_output(True)                  # the 1 kHz square wave on the COMP pin
scope.trigger(source="CH1", edge="rise", level=1.0, sweep="auto")
scope.run()

frame = scope.wait_frame(timeout=5)
ap.log("CH1 frequency:", f"{scope.measure('CH1', ['freq'], frame=frame)['freq']:.4g} Hz")
scope.reference_output(False)
scope.stop()
''',

    "Oscilloscope - average several captures": r'''import statistics
import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.set(timebase_s=2e-3)
scope.run()

freqs, pk2pk = [], []
for frame in scope.capture(6, timeout=10):     # the next six frames
    m = scope.measure("CH1", ["freq", "pk2pk"], frame=frame)
    freqs.append(m["freq"])
    pk2pk.append(m["pk2pk"])
scope.stop()

ap.log(f"frequency {statistics.mean(freqs):.2f} Hz  (spread {statistics.pstdev(freqs):.3f} Hz)")
ap.log(f"peak to peak {statistics.mean(pk2pk):.3f} V  (spread {statistics.pstdev(pk2pk) * 1e3:.1f} mV)")
''',

    "Oscilloscope - single shot": r'''import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.trigger(source="CH1", edge="rise", level=1.5, sweep="normal", position=0.2)

scope.single()                                 # arm: the next triggered frame, then stop
frame = scope.wait_frame(timeout=5, triggered=True)      # single() then wait_frame() never misses the frame
ap.log(f"triggered at sample {frame.trigger_index} of {frame.n} (position 0.2 = {0.2 * frame.n:.0f})")
ap.wait_until(lambda: scope.status()["run"] == "stop", timeout=3)      # a single shot stops itself after its frame
ap.log("the scope now:", scope.status()["run"])
''',

    "Oscilloscope - trigger on a falling edge": r'''import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.set(timebase_s=2e-3)
for edge in ("rise", "fall"):
    scope.trigger(source="CH1", edge=edge, level=1.5, sweep="auto", position=0.25, holdoff=1e-6)
    scope.run()
    frame = scope.wait_frame(timeout=5, triggered=True)
    y = frame.channels["CH1"]
    i = frame.trigger_index
    ap.log(f"{edge:<4}: trigger index {i}, voltage before {y[i - 5]:.2f} V, after {y[i + 5]:.2f} V")
scope.stop()
''',

    "Oscilloscope - autoset": r'''import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.set(timebase_s=0.2, channels={"CH1": {"range_v": 50.0}})     # badly set on purpose
scope.run()
ap.sleep(0.5)

chosen = scope.autoset()                       # the scope chooses ranges, timebase and trigger for the signal
ap.log(f"timebase {chosen['timebase_s'] * 1e3:g} ms/frame, CH1 range {chosen['channels']['CH1']['range_v']:g} V")
ap.log(f"trigger: {chosen['trigger']['source']} {chosen['trigger']['condition']} at {chosen['trigger']['level']:.2f} V")
scope.stop()
''',

    "Oscilloscope - two channels": r'''import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.set(timebase_s=2e-3)
scope.run()
frame = scope.wait_frame(timeout=5)
scope.stop()

for channel in sorted(frame.channels):
    m = scope.measure(channel, ["freq", "pk2pk", "mean", "rms"], frame=frame)
    ap.log(f"{channel}: {m['freq']:7.1f} Hz  {m['pk2pk']:5.2f} Vpp  mean {m['mean']:6.3f} V  rms {m['rms']:5.3f} V")
''',

    "Oscilloscope - save a frame and read it back": r'''import numpy as np
import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.run()
frame = scope.wait_frame(timeout=5)
scope.stop()

rows = ap.export.frame(frame, "captures/frame.csv")      # time_s, CH1_V, CH2_V; the folders are made
path = ap.resolve_path("captures/frame.csv")
data = np.loadtxt(path, delimiter=",", skiprows=2)       # line 1 is a comment, line 2 the column names
ap.log(rows, "rows written;", data.shape, "read back; columns: time, CH1, CH2")
ap.log(f"time {data[0, 0] * 1e3:.2f} .. {data[-1, 0] * 1e3:.2f} ms, CH1 {data[:, 1].min():.2f} .. {data[:, 1].max():.2f} V")
''',

    "Oscilloscope - spectrum of a frame with numpy": r'''import numpy as np
import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.set(timebase_s=5e-3)
scope.run()
frame = scope.wait_frame(timeout=5)
scope.stop()

y = frame.channels["CH2"].astype(float)
y -= y.mean()
spectrum = np.abs(np.fft.rfft(y * np.hanning(len(y))))
freqs = np.fft.rfftfreq(len(y), 1 / frame.sample_rate)
peak = int(np.argmax(spectrum))
ap.log(f"CH2: {len(y)} points at {frame.sample_rate:g} Sa/s, strongest component {freqs[peak]:.0f} Hz")
for i in np.argsort(spectrum)[::-1][:3]:
    ap.log(f"   {freqs[i]:8.0f} Hz   {spectrum[i]:8.1f}")
''',

    "Oscilloscope - levels and noise from the samples": r'''import numpy as np
import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.set(timebase_s=2e-3)
scope.run()
frame = scope.wait_frame(timeout=5)
scope.stop()

y = frame.channels["CH1"].astype(float)            # volts at the probe tip, one value per sample
low, high = np.percentile(y, 5), np.percentile(y, 95)
ap.log(f"low level {low:.3f} V, high level {high:.3f} V, swing {high - low:.3f} V")
ap.log(f"clipped: {any(frame.clipped.values())}, samples {len(y)}, mean {y.mean():.3f} V, std {y.std():.3f} V")
counts, edges = np.histogram(y, bins=8)
for n, a, b in zip(counts, edges, edges[1:]):
    ap.log(f"{a:6.2f} .. {b:6.2f} V  {'#' * int(n * 60 / counts.max())}")
''',

    "Oscilloscope - the timebase and the sample rate": r'''import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.run()
ap.log("frame length  sample rate  points")
for frame_s in (1e-3, 5e-3, 20e-3, 100e-3):
    scope.timebase(frame=frame_s)              # the duration of a frame (or per_div=, or sample_rate=)
    frame = scope.wait_frame(timeout=5)
    ap.log(f"{frame_s * 1e3:9g} ms  {frame.sample_rate:10g} Sa/s  {frame.n}")
scope.stop()
''',

    "Oscilloscope - eye diagram: height, width and jitter": r'''import numpy as np
import ampersift as ap

SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar: "DPO4034" ...
CHANNEL = "CH1"                                # the channel that carries the digital signal
BIT_RATE = None                                # bits per second; None = found from the edges of every frame (for a clock: 1000 folds it on its period)

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.run()

# An eye diagram lays the waveform of many frames over each other, folded on the bit time. The simulated CH1 is a 1 kHz square wave: a bit (one
# unit interval, UI) is half a period, 0.5 ms, and the picture shows both of its phases, high-low-high and low-high-low, crossing in an X at 0.5 and 1.5.
# The clock is recovered from the edges of every frame. BIT_RATE = 1000 (the frequency of a clock) folds a square wave on its whole period instead.
eye = scope.eye(n=15, channel=CHANNEL, bit_rate=BIT_RATE, ui=2)
m = eye.metrics()
what = f"clock {m['bit_rate']:.1f} Hz, 1 period = {m['ui_s'] * 1e6:.1f} us" if m["clock"] else f"{m['bit_rate']:.1f} bit/s, 1 UI = {m['ui_s'] * 1e6:.1f} us"
ap.log(f"{eye.frames} frames ({eye.skipped} skipped): {what}")
ap.log(f"rails {m['low_v']:.2f} V .. {m['high_v']:.2f} V, eye height {m['eye_height_v']:.2f} V, SNR {m['snr']:.1f}")
ap.log(f"eye width {m['eye_width_ui']:.2f} UI, jitter {m['jitter_rms_s'] * 1e9:.0f} ns rms / {m['jitter_pp_s'] * 1e9:.0f} ns p-p, "
       f"crossing at {m['crossing_pct']:.0f} % of the swing")

# The density itself: rows are volts (eye.y_axis()), columns unit intervals (eye.x_axis(), 0 .. 2: half an eye, a whole eye, half an eye, the
# crossings at 0.5 and 1.5). The eye of a plain clock is its two rails with the edges crossing at 0.5 and 1.5; random bits give the familiar open eye.
density = eye.density(gamma=0.5)
cells = np.array([[block.max() for block in np.array_split(row, 64, axis=1)] for row in np.array_split(density, 14, axis=0)])
for row in cells[::-1]:                                          # (the highest voltage on top)
    ap.log("".join(" .:-=+*#%@"[min(9, int(v * 9.99))] for v in row))
scope.stop()
''',

    "Oscilloscope - eye mask test: pass or fail and the margin": r'''import ampersift as ap

SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar
CHANNEL = "CH1"

scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.run()
eye = scope.eye(n=15, channel=CHANNEL)

# A mask is a region the eye must keep out of. Its coordinates are one unit interval: u 0 .. 1 across the bit (0.5 is the middle of the eye)
# and level 0 .. 1 from the low to the high rail, so it does not depend on the volts. The share of samples inside it is the hit ratio; the
# margin says how many percent the mask could grow before the eye touches it (negative: how much it must shrink).
for name in ("hexagon", "diamond", "rectangle"):
    r = eye.mask_test(name)
    ap.log(f"{name:<10} {'PASS' if r['passed'] else 'FAIL'}  margin {r['margin_pct']:+6.1f} %   {r['hit_ratio'] * 100:.3g} % of the samples inside")

# Your own mask: polygons of (u, level); a few samples inside may be allowed. A tall, wide box in the middle of the eye:
box = [[(0.30, 0.20), (0.70, 0.20), (0.70, 0.80), (0.30, 0.80)]]
r = eye.mask_test(box, allowed=1e-4, top=1.25, bottom=-0.25)
ap.log("own box:", "PASS" if r["passed"] else "FAIL", f"margin {r['margin_pct']:+.1f} %")
scope.stop()
''',

    "Oscilloscope - limit test, statistics, a sweep and a log": r'''import ampersift as ap

SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar
scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.run()

# 1. Go / no-go: does CH1 keep to its limits in each of five frames? (the simulated CH1 is a 1 kHz square wave of 3.3 V)
r = ap.scopetest.check(scope, {"freq": (990, 1010), "pk2pk": (3.0, 3.6)}, channel="CH1", frames=5)
ap.log("PASS" if r["passed"] else "FAIL", f"({r['frames']} frames)", r["failed"] or "")
for row in r["results"]:
    ap.log(f"  {row['label']:<18}{row['value']:12.6g} {row['unit']:<3} within {row['low']:g} .. {row['high']:g}   margin {row['margin']:+.4g}   {row['fails']} frames out")

# 2. The statistics of measurements over ten frames.
for kind, s in ap.scopetest.stats(scope, ["freq", "pk2pk", "rms"], frames=10).items():
    ap.log(f"{kind:<6} mean {s['mean']:.6g} {s['unit']}  std {s['std']:.3g}  min {s['min']:.6g}  max {s['max']:.6g}  ({s['n']} frames)")

# 3. Step a setting and measure at each step: the peak-to-peak at three ranges of CH1. The range - and whether the scope was running - are put back.
for row in ap.scopetest.sweep(scope, "range", [5, 10, 20], kinds=["pk2pk"], frames=2, settle=0.2, limits={"pk2pk": (3.0, 3.6)}):
    ap.log(f"range {row['value']:>3g} V: {row['measurements']['pk2pk']['mean']:.3f} V peak to peak", "ok" if row["passed"] else "out of limits")

# 4. A CSV of a measurement every 0.1 s (for hours in a real test: duration=3600); the file is complete up to its last row whatever happens.
n = ap.scopetest.log(scope, "scope_log.csv", ["freq", "pk2pk"], interval=0.1, count=5, limits={"freq": (990, 1010)})
ap.log(n, "rows written to", ap.resolve_path("scope_log.csv"))
scope.stop()
''',

    "Oscilloscope - golden waveform mask: pass or fail a whole waveform": r'''import ampersift as ap

SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar
scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.run()

# A golden waveform: the mean of 10 frames of a good unit, widened by 0.4 V, by 80 us early or late and by 4 sigma of its own noise.
mask = ap.scopetest.make_mask(scope, "CH1", frames=10, tolerance=0.4, time_tolerance=80e-6, sigma=4, name="good unit")
path = ap.scopetest.save_mask(mask, "golden_mask.json")          # keep it for the production test (load_mask / mask_check read the file)
ap.log(f"mask '{mask['name']}': {len(mask['t'])} points over {(mask['t'][-1] - mask['t'][0]) * 1e3:.1f} ms, saved to {path}")

# Is the waveform still inside it? Five frames of the same signal.
r = ap.scopetest.mask_check(scope, str(path), frames=5)
ap.log("PASS" if r["passed"] else "FAIL", f"({r['frames']} frames, {r['violations']} samples outside, nearest approach {r['min_margin'] * 1e3:.0f} mV)")

# A unit that is wrong: the same frames with the amplitude 30 % too big. The mask says where it first leaves the band and by how much.
bad = [type(f)(**{**f.__dict__, "channels": {k: v * 1.3 for k, v in f.channels.items()}}) for f in scope.capture(2)]
r = ap.scopetest.mask_check(bad, mask)
first = r["results"][0]
ap.log("PASS" if r["passed"] else "FAIL", f"- {r['failed']} of {r['frames']} frames out, worst {r['worst_excess'] * 1e3:.0f} mV beyond the band,",
       f"first outside at {first['first_t'] * 1e3:.3f} ms from the trigger")

# A band is the simplest mask: the signal must stay between -0.5 V and 4.5 V over the whole frame, with a keep-out area it must never enter.
rails = ap.scopetest.make_mask(low=-0.5, high=4.5, t0=-0.002, t1=0.002, keepout=[[(0.0, 1.0), (0.0002, 1.0), (0.0002, 2.0), (0.0, 2.0)]])
ap.log("rails with a keep-out area:", "PASS" if ap.scopetest.mask_check(scope, rails, frames=3)["passed"] else "FAIL (the edge passes through the keep-out area)")
scope.stop()
''',

    "Oscilloscope - a test sequence with an HTML report": r'''import ampersift as ap

SCOPE = ""                                     # "" = a simulated scope, or the name of your own in the sidebar
scope = ap.scope(SCOPE) if SCOPE else ap.add_device("scope", simulated=True, connect=True, reuse=True)
psu = ap.add_device("psu", name="Test supply", simulated=True, connect=True, reuse=True)      # a step can switch anything: here a supply

golden = ap.scopetest.make_mask(scope, "CH1", frames=5, tolerance=0.5, time_tolerance=100e-6, name="golden unit")

# A test is a list of steps. Each can change things (do, scope), wait (settle), capture frames and check them (limits, mask, kinds).
steps = [
    {"name": "supply on", "do": lambda: (psu.set_voltage(3.3), psu.output(True)), "limits": {"freq": (990, 1010), "pk2pk": (3.0, 3.6)}, "kinds": ["rms", "mean"], "frames": 3},
    {"name": "waveform against the golden unit", "mask": golden, "frames": 3},
    {"name": "range 20 V", "scope": {"range": 20}, "limits": {"pk2pk": (3.0, 3.6)}},
    {"name": "duty cycle (this one fails: the square wave is 50 %)", "limits": {"pos_duty": (55, 60)}},
    {"name": "not reached", "limits": {"freq": (990, 1010)}},
]
result = ap.scopetest.sequence(scope, steps, title="Bench check", operator="me", report="bench_check.html", stop_on_fail=True)
ap.log("PASS" if result["passed"] else "FAIL", f"in {result['duration']:.1f} s")
for s in result["steps"]:
    ap.log(f"  {s['name']:<55} " + ("PASS" if s["passed"] else "not run" if s["skipped"] else "FAIL " + ", ".join(s["failed"] or [s["error"] or ""])))
psu.output(False)
ap.log("report:", result["report"])                                          # one HTML file: verdict, every step, the limits, the waveforms with their mask
''',

    "Oscilloscope - what each model has": r'''import ampersift as ap

# A scope's hardware profile says what a setting may be; no connection is needed to read it.
models = ("vds1022", "vds1022i", "hantek6022be", "usbscope50", "dpo4034")
ap.log(f"{'model':<14}{'channels':<22}{'ranges (V full screen)':<34}{'couplings':<14}MULTI modes")
for model in models:
    hw = ap.add_device("scope", name=model, simulated=True, model=model).hardware
    ranges = f"{hw.ranges[0]:g} .. {hw.ranges[-1]:g} ({len(hw.ranges)})"
    ap.log(f"{model:<14}{','.join(hw.channels):<22}{ranges:<34}{','.join(hw.couplings):<14}{','.join(hw.multi_modes) or '-'}")
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW: frozenset = frozenset()
