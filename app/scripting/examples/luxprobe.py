"""Examples: LuxProbe - reading displays, lamps, dials and counters from a camera. They use the simulated probe (a virtual panel photographed by a virtual
camera), so they run without a camera; with a real one add the device with ``backend=`` and ``camera=`` and define its regions in the LuxProbe tab."""
from __future__ import annotations

EXAMPLES = {
    "LuxProbe - read the simulated panel": r'''import ampersift as ap

lp = ap.add_device("luxprobe", simulated=True, connect=True, reuse=True)      # a virtual panel: a display, two lamps, a dial, an LCD, a counter, a clock
lp.wait_for("display")                                                         # the first usable reading of the display
for name, prop in lp.properties().items():
    flag = "" if prop["valid"] else "   (not readable now)"
    ap.log(f"{name:20} {prop['text']:>12} {prop['unit']:4} confidence {prop['confidence'] * 100:3.0f}%{flag}")
ap.log("the display shows", lp.value("display"), "V; the camera delivers", lp.status()["fps"], "pictures a second")
''',

    "LuxProbe - wait for a lamp and follow a value": r'''import ampersift as ap

lp = ap.add_device("luxprobe", simulated=True, connect=True, reuse=True)
ap.log("power lamp:", lp.wait_for("power_led", "on", timeout=10)["text"])
ap.log("fault lamp:", lp.wait_for("fault_led", "blink", timeout=15)["text"],         # a lamp that switches on and off is "blink", with its rate
       f"at {lp.value('fault_led.blink_hz'):.2f} Hz")
last = lp.properties()["clock"]["text"]
for _ in range(3):
    clock = lp.wait_change("clock", timeout=5)                                 # returns when the reading is different
    ap.log("clock", last, "->", clock["text"])
    last = clock["text"]
ap.log("the numeric properties are channels too:", [c.name for c in lp.channels()][:6], "...")
''',

    "LuxProbe - define regions from a script": r'''import ampersift as ap

lp = ap.add_device("luxprobe", name="Define demo", simulated=True, reuse=True)
lp.set_profile({"rois": []})                                                   # start from an empty profile
lp.set_corners(None)                                                           # no warp: the plane is the whole picture
lp.add_region("volts", [0.04, 0.07, 0.40, 0.26], "seven_segment", {"digits": 4}, unit="V")         # [x, y, w, h] in 0..1 of the plane
lp.add_region("clock", [0.72, 0.53, 0.24, 0.40], "clock", {"seconds": True})
ap.log("regions:", lp.regions())
for decoder in ap.vision.decoders():
    ap.log(f"  {decoder['kind']:16} {len(decoder['params'])} settings, outputs: {[o['key'] or 'value' for o in decoder['outputs']]}")
try:
    lp.add_region("broken", [0.5, 0.5, 0.9, 0.9], "led")                      # a mistake is explained, and changes nothing
except ap.DeviceError as exc:
    ap.log("refused:", exc)
path = lp.save_profile("results/define_demo.luxprobe.json")                    # the profile can be loaded into another probe or computer
ap.log("saved", path)
''',

    "LuxProbe - decode a picture without a device": r'''import ampersift as ap

lp = ap.add_device("luxprobe", simulated=True, connect=True, reuse=True)
picture = lp.frame()                                                           # any numpy array (h, w, 3) or the path of a picture file will do
result = ap.vision.analyse(picture, lp.profile())                              # no camera and no device needed for this call
for name in ("display", "lcd", "counter", "clock", "pressure"):
    p = result["properties"][name]
    ap.log(f"{name:10} {p['text']:>12} {p['unit']:4} valid={p['valid']}")
ap.log("analysed in", round(result["ms"], 1), "ms; the picture was", result["frame"], "pixels")
''',

    "LuxProbe - teach a lamp and save the picture with the values": r'''import ampersift as ap

lp = ap.add_device("luxprobe", simulated=True, connect=True, reuse=True)
lp.set_profile(lp.profile())                                                   # store the (demo) profile with the source so that the lesson is kept
lp.wait_for("power_led", "on")
learnt = lp.teach("power_led", state="on", color="go")                         # what the lamp looks like when it is on, and what to call its colour
ap.log("learnt:", sorted(learnt))
ap.log("the lamp's colour is now called", lp.wait_for("power_led.color", "go")["text"])
path = lp.snapshot("results/luxprobe.png", overlay=True)                       # the regions and values drawn over the picture, as in Run mode
ap.log("saved", path)
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW: frozenset = frozenset()
