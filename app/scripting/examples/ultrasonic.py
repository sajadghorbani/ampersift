"""Examples: ultrasonic sensors - the PGA460 application's measurement rounds on its debug UART, charted live. Without a UART they replay a built-in
sample, so they run without hardware (and without the board, the build and the flashing the original command line script did)."""
from __future__ import annotations

EXAMPLES = {
    "PGA460 - nearest object and echo dump from the debug UART": r'''import math
import re
import statistics
from collections import deque

import ampersift as ap

# The pga460 application runs measurement rounds back to back and prints them on its debug UART. This script reads that UART (the application
# only listens), follows the nearest object of both presets over the rounds and draws the echo data dump of preset 2 against distance.
UART = ""                  # the name of a UART in the sidebar that listens to the debug UART of the app (921600 bit/s); "" = see PORT
PORT = "COM6"                  # "COM6": add (once, found again at the next run) a UART called "PGA460" on this port at 921600 bit/s instead
LOG = ""                   # no UART: a text file with a captured output of the app (path as for any script); "" = a built-in sample
TAB = "PGA460"             # a tab name (made the first time, found again at every run) or "" for the tab this script is in
ROUNDS = 0                 # stop after this many rounds; 0 = until you press Stop (a log or the sample ends with its last round)
MAX_DISTANCE_M = 2.0       # distance range of the charts

BAUD = 921600              # DEBUG_BAUDRATE of the app
SPEED_OF_SOUND_MPS = 343   # PGA460_SPEED_SOUND_MPS in the driver
EDD_SAMPLES = 128          # PGA460_EDD_LEN in the driver
RECORD_US = 40960          # record time of the dump when the app does not print it (preset 2 of the MURATA_MA40H1S_R transducer preset)
HISTORY_ROUNDS = 150       # rounds the trend shows
OBJECT_MARKERS = 8         # object lines drawn over the echo dump
# Display-only smoothing: median rejects isolated spikes; EMA reduces round-to-round jitter.
# Set ECHO_MEDIAN_ROUNDS = 1 and ECHO_SMOOTH_TAU_S = 0 for the raw curve.
ECHO_MEDIAN_ROUNDS = 3
ECHO_SMOOTH_TAU_S = 0.12    # seconds; larger = steadier, with more motion lag
ECHO_RESET_GAP_S = 1.0     # discard old filter state after a pause
REDRAW_S = 0.10             # the cards are drawn at most this often (the rounds come faster than the eye)
LOG_EVERY = 10             # the console gets the first round and every n-th
ROUND_TIMEOUT_S = 30       # a live UART that is silent this long is reported
PRESET_COLOR = {1: "#2a78d6", 2: "#eb6834"}
MUTED = "#898781"

ROUND_RE = re.compile(r"--- round")
PRESET_RE = re.compile(r"measurement preset (\d): ")
OBJECT_RE = re.compile(r"object \d+: (\d+) mm")
TEMPERATURE_RE = re.compile(r"temperature = (-?\d+\.\d) C")
NOISE_RE = re.compile(r"noise = (\d+)")
SETTINGS_RE = re.compile(r"preset 2: (\d+) Hz, (\d+) mA, (\d+) pulses")
RECORD_RE = re.compile(r"echo dump record = (\d+) us")
DUMP_RE = re.compile(r"echo dump preset (\d): ok")


def new_round(t):
    return {"objects": {1: [], 2: []}, "dump": None, "record_us": None, "time": t}


class RoundParser:
    """Collects the lines of one measurement round and returns the round when it is complete.

    Temperature, noise and the burst settings are not printed in every round, the parser keeps the last values.
    """

    def __init__(self):
        self.current = None
        self.preset = None
        self.dump = None
        self.temperature = None
        self.noise = None
        self.settings = None

    def feed(self, line, t):
        fields = line.split()
        if self.dump is not None:
            if fields and all(field.isdigit() for field in fields):
                self.dump.extend(int(field) for field in fields)
                if any(not 0 <= value <= 255 for value in self.dump) or len(self.dump) > EDD_SAMPLES:
                    self.dump = None
                    return None
                if len(self.dump) < EDD_SAMPLES:
                    return None
                self.current["dump"] = self.dump[:EDD_SAMPLES]      # the echo dump is the last step of a round
                self.dump = None
                finished, self.current = self.current, None
                return finished
            self.dump = None                                        # incomplete dump
        if ROUND_RE.search(line):
            finished, self.current = self.current, new_round(t)
            self.preset = None
            return finished
        if match := TEMPERATURE_RE.search(line):
            self.temperature = float(match[1])
        elif match := NOISE_RE.search(line):
            self.noise = int(match[1])
        elif match := SETTINGS_RE.search(line):
            self.settings = (int(match[1]), int(match[2]), int(match[3]))
        elif self.current is None:
            return None
        elif match := PRESET_RE.search(line):
            self.preset = int(match[1])
        elif (match := OBJECT_RE.search(line)) and self.preset:
            self.current["objects"][self.preset].append(int(match[1]) / 1000)
        elif match := RECORD_RE.search(line):
            self.current["record_us"] = int(match[1])
        elif (match := DUMP_RE.search(line)) and int(match[1]) == 2:
            self.dump = []
        return None


class EchoFilter:
    """Filter corresponding amplitude bins over time, without shifting distance bins.

    Updated once per complete dump, even if several rounds arrive per redraw.
    Raw dump bytes remain available in each round for inspection.
    """

    def __init__(self):
        self.frames = deque(maxlen=max(1, ECHO_MEDIAN_ROUNDS))
        self.value = None
        self.last_time = None
        self.record_us = None
        self.settings = None

    def update(self, round_, settings):
        raw = round_["dump"]
        if raw is None:
            return
        now = round_["time"]
        record_us = round_["record_us"] or RECORD_US
        dt = None if self.last_time is None else now - self.last_time
        reset = (self.value is None or record_us != self.record_us
                 or settings != self.settings or dt is None
                 or dt < 0 or dt > ECHO_RESET_GAP_S)
        if reset:
            self.frames.clear()
        self.frames.append(raw[:])
        median = [statistics.median(values) for values in zip(*self.frames)]
        # Logs can have identical timestamps: still advance one nominal display step.
        alpha = 1.0 if reset or ECHO_SMOOTH_TAU_S <= 0 else -math.expm1(
            -max(dt, REDRAW_S if dt == 0 else 0) / ECHO_SMOOTH_TAU_S)
        self.value = median if reset else [
            old + alpha * (new - old) for old, new in zip(self.value, median)]
        round_["display_dump"] = self.value[:]
        self.last_time, self.record_us, self.settings = now, record_us, settings


def sample_log(rounds=14):
    """What the app prints, made up: a hand moving in front of the sensor, a wall behind it, an echo dump of preset 2 in every round."""
    seed, out = 7, ["pga460 application", "burst preset 2: 58000 Hz, 100 mA, 16 pulses"]
    for n in range(rounds):
        near, wall = 0.55 + 0.25 * math.sin(n / 3), 1.65
        lost = n == 6                                               # one round without the hand
        out += [f"--- round {n + 1}", "measurement preset 1: ok"]
        out += [] if lost else [f"  object 1: {near * 1000:.0f} mm"]
        out += ["measurement preset 2: ok"] + ([] if lost else [f"  object 1: {near * 1000:.0f} mm"]) + [f"  object 2: {wall * 1000:.0f} mm"]
        if n % 5 == 0:
            out += [f"temperature = {23.5 + n * 0.1:.1f} C", f"noise = {11 + n % 4}"]
        dump = []
        for i in range(EDD_SAMPLES):
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            value = 10 + (seed >> 16) % 9 + 255 * math.exp(-i / 3)           # the ring-down of the transducer
            for d, gain in ((near, 1.0), (wall, 0.6)):
                if not (lost and d == near):
                    index = d * 2 / SPEED_OF_SOUND_MPS * 1e6 / (RECORD_US / EDD_SAMPLES) - 0.5
                    value += 230 * gain / (1 + d) * math.exp(-0.5 * ((i - index) / 2.2) ** 2)
            dump.append(min(255, int(value)))
        out += [f"echo dump record = {RECORD_US} us", "echo dump preset 2: ok"]
        out += [" ".join(str(v) for v in dump[k:k + 16]) for k in range(0, EDD_SAMPLES, 16)]
    return "\n".join(out)


class Live:
    """The lines a UART gets from now on."""

    def __init__(self, uart):
        self.uart, self.pos = uart, uart.mark()

    def next(self):
        got = self.uart.lines(since=self.pos)
        if got:
            self.pos = got[-1].seq + 1
        return [(ln.t, ln.text.replace("\0", "")) for ln in got]


class Replay:
    """A text, one round at a time."""

    def __init__(self, text):
        self.blocks, block = [], []
        for line in text.replace("\0", "").splitlines():
            if ROUND_RE.search(line) and block:
                self.blocks.append(block)
                block = []
            block.append(line)
        self.blocks.append(block)
        self.blocks.reverse()

    def next(self):
        if not self.blocks:
            return None
        now = ap.now()
        return [(now, line) for line in self.blocks.pop()]


def distance_m(time_us):
    return time_us * 1e-6 * SPEED_OF_SOUND_MPS / 2


def nearest(round_, preset):
    objects = round_["objects"][preset]
    return objects[0] if objects else math.nan


def format_distance(value):
    return "none" if math.isnan(value) else f"{value:.2f} m"


# The source: a UART of the sidebar, a new one on PORT, a captured text, or the sample
uart = None
if UART:
    uart = ap.uart(UART)
elif PORT:
    uart = ap.add_device("uart", name="PGA460", port=PORT, baudrate=BAUD, reuse=True)
if uart is not None:
    uart.connect()
    source, pace = Live(uart), 0.05
    ap.log(f"live view of {uart.name}, press Stop to end it")
else:
    source, pace = Replay(ap.resolve_path(LOG).read_text(encoding="ascii", errors="replace") if LOG else sample_log()), 0.15 if not LOG else 0.0
    ap.log(f"replaying {LOG or 'the built-in sample'}: set UART or PORT for the real thing")

# The cards: the readings the widgets show are signals; the two charts are plot cards (all found again at the next run)
near1 = ap.signal("Nearest object, preset 1", unit="m")
near2 = ap.signal("Nearest object, preset 2", unit="m")
temperature = ap.signal("PGA460 temperature", unit="°C")
noise = ap.signal("PGA460 noise")
tab = ap.workspace.tab(TAB)
ap.workspace.panel(
    "w_readout", tab=tab, title="Nearest object, preset 2",
    sync_group="", keys=[near2.key, near1.key], window_s=10.0,
    options={"bar": True, "large": False},
)
ap.workspace.panel(
    "w_live", tab=tab, title="PGA460 readings", sync_group="",
    keys=[s.key for s in (near1, near2, temperature, noise)],
    window_s=10.0, options={},
)
echo = ap.workspace.plot("Echo data dump, preset 2", tab=tab, x_label="distance (m)", y_label="amplitude")
trend = ap.workspace.plot("Nearest object per round", tab=tab, x_label="round", y_label="distance (m)")

# Shares of the tab: (left, top, width, height). Move the cards by hand, then Layout > Save the tab's layout into this script writes them here.
ap.workspace.arrange(tab, {
    "Nearest object, preset 2": (0, 0, 0.341, 0.226),
    "PGA460 readings": (0, 0.233, 0.341, 0.256),
    "Echo data dump, preset 2": (0.345, 0, 0.655, 0.489),
    "Nearest object per round": (0, 0.495, 0.341, 0.505),
    "scripts": (0.345, 0.495, 0.655, 0.505),
}, missing="ignore")


rounds = deque(maxlen=HISTORY_ROUNDS)
parser = RoundParser()
echo_filter = EchoFilter()
markers = set()  # stable series names prevent remove/recreate flicker


def draw():
    latest = rounds[-1]
    for value, signal in ((nearest(latest, 1), near1), (nearest(latest, 2), near2)):
        if not math.isnan(value):                                   # (a round without an object leaves the readout where it was; the trend has a gap)
            signal.set(value)
    if parser.temperature is not None:
        temperature.set(parser.temperature)
    if parser.noise is not None:
        noise.set(parser.noise)

    dumped = next((r for r in reversed(rounds) if r["dump"]), None)
    if dumped is not None:
        sample_us = (dumped["record_us"] or RECORD_US) / EDD_SAMPLES
        x = [distance_m((i + 0.5) * sample_us) for i in range(EDD_SAMPLES)]
        shown = [i for i, d in enumerate(x) if d <= MAX_DISTANCE_M]
        echo.line("echo dump", [x[i] for i in shown], [dumped.get("display_dump", dumped["dump"])[i] for i in shown], color=PRESET_COLOR[2], width=1.8)
        active = set()
        for index, d in enumerate(sorted(dumped["objects"][2])[:OBJECT_MARKERS]):
            if 0 <= d <= MAX_DISTANCE_M:
                name = f"object {index + 1}"
                active.add(name)
                echo.line(name, [d, d], [0, 255], color=MUTED, width=1)
        for name in markers - active:
            echo.remove(name)
        markers.clear()
        markers.update(active)

    numbers = [r["number"] for r in rounds]
    for preset in (1, 2):
        trend.line(f"Preset {preset}", numbers, [nearest(r, preset) for r in rounds], color=PRESET_COLOR[preset], symbols=True)


count, dirty, last_draw, last_round, warned = 0, False, -1e9, ap.now(), False
while True:
    batch = source.next()
    if batch is None:                                               # a log or the sample is over
        break
    for t, text in batch:
        finished = parser.feed(text, t)
        if finished is None:
            continue
        count += 1
        finished["number"] = count
        echo_filter.update(finished, parser.settings)
        rounds.append(finished)
        dirty, last_round, warned = True, ap.now(), False
        if count == 1 or count % LOG_EVERY == 0:
            details = [f"preset 1 {format_distance(nearest(finished, 1))}", f"preset 2 {format_distance(nearest(finished, 2))}"]
            if parser.temperature is not None:
                details.append(f"{parser.temperature:.1f} C")
            if parser.noise is not None:
                details.append(f"noise {parser.noise}")
            if parser.settings is not None:
                details.append("%.1f kHz, %d mA, %d pulses" % (parser.settings[0] / 1000, parser.settings[1], parser.settings[2]))
            ap.log(f"round {count}: " + ", ".join(details))
        if ROUNDS and count >= ROUNDS:
            break
    if dirty and ap.now() - last_draw >= REDRAW_S:
        draw()
        dirty, last_draw = False, ap.now()
    if ROUNDS and count >= ROUNDS:
        break
    if uart is not None and not warned and ap.now() - last_round > ROUND_TIMEOUT_S:
        ap.log(f"no round from {uart.name} for {ROUND_TIMEOUT_S} s: is the app running, the port right and the bit rate {BAUD}?", level="warning")
        warned = True
    ap.sleep(pace)
if dirty:
    draw()
ap.log(f"{count} rounds; the charts are in the {tab!r} tab")

''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW = frozenset(EXAMPLES)
