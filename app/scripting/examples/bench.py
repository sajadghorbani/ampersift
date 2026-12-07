"""Examples: bench instruments - power supplies, multimeters, RF attenuators, the climate chamber.

They all make simulated devices (these examples switch outputs and change setpoints: point them at your own instruments on purpose,
with ap.psu("<name>") and so on, and check the limits first)."""
from __future__ import annotations

EXAMPLES = {
    "Power supply - set, read, sweep": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
psu.set_current_limit(0.5)
psu.set_voltage(3.3)
psu.output(True)
ap.sleep(1)
ap.log(f"supply: {psu.voltage():.3f} V, {psu.current() * 1000:.1f} mA")

# the Sweep card's program text: a step, a ramp, a hold, then back to the first value
run = ap.sweep.run(psu, "1V 1s, ramp 3V 2s, 3V 1s, then return", time_scale=2)
ap.log("sweep", run.state, "- the supply is at", f"{psu.status()['vset']:.2f} V")
psu.output(False)
''',

    "Power supply - ramp the voltage and tabulate the readings": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
psu.set_current_limit(1.0)
rows = []
try:
    psu.set_voltage(0.0)
    psu.output(True)
    for volts in (1.0, 2.0, 3.0, 4.0, 5.0):
        psu.set_voltage(volts)
        ap.sleep(0.8)                          # the supply measures about every 0.3 s
        rows.append((volts, psu.voltage(), psu.current(), psu.power()))
finally:
    psu.output(False)

ap.log(" set     measured    current     power")
for v_set, v, i, p in rows:
    ap.log(f"{v_set:4.1f} V  {v:7.3f} V  {i * 1e3:7.1f} mA  {p:6.3f} W")
''',

    "Power supply - current limit and setpoints": r'''import ampersift as ap

psu = ap.add_device("psu", simulated=True, connect=True)
ap.log(f"this model: up to {psu.max_voltage:g} V and {psu.max_current:g} A, output switch: {psu.has_output_switch}")

for amps in (0.1, 0.5, 1.0):
    taken = psu.set_current_limit(amps)        # returns the limit as the supply took it
    ap.sleep(0.5)
    ap.log(f"asked {amps:g} A, took {taken:g} A, setpoints read back: {psu.status().get('iset')}")

try:
    psu.set_current_limit(psu.max_current * 2)
except ap.DeviceError as exc:
    ap.log("refused:", exc.message, level="warning")
''',

    "Power supplies - power up and down in sequence": r'''import ampersift as ap

vdd = ap.add_device("psu", name="VDD", simulated=True, connect=True)
vio = ap.add_device("psu", name="VIO", simulated=True, connect=True)
vdd.set_voltage(3.3)
vio.set_voltage(1.8)

try:
    for rail in (vdd, vio):                    # up: core first, then I/O
        rail.output(True)
        ap.log(rail.name, "on")
        ap.sleep(0.4)
    ap.sleep(1)
    ap.log(f"running: VDD {vdd.voltage():.2f} V, VIO {vio.voltage():.2f} V")
finally:
    for rail in (vio, vdd):                    # down in the opposite order, also when something failed or Stop was pressed
        rail.output(False)
        ap.log(rail.name, "off")
''',

    "Multimeter - statistics of ten readings": r'''import statistics
import ampersift as ap

meter = ap.add_device("meter", simulated=True, connect=True)
meter.set_speed("F")                           # fast readings
values = [meter.measure(timeout=5) for _ in range(10)]    # each call waits for the next reading

ap.log(f"{meter.function}: mean {statistics.mean(values):.5f}, stdev {statistics.stdev(values) * 1e3:.3f} m, "
       f"min {min(values):.5f}, max {max(values):.5f}")
''',

    "Multimeter - log readings to a CSV file": r'''import csv
import ampersift as ap

meter = ap.add_device("meter", simulated=True, connect=True)
path = ap.resolve_path("logs/dmm.csv")
path.parent.mkdir(parents=True, exist_ok=True)

with open(path, "w", newline="", encoding="utf-8") as fh:
    writer = csv.writer(fh)
    writer.writerow(["session_s", "value"])
    end = ap.now() + 2.5
    while ap.now() < end:
        writer.writerow([f"{ap.now():.3f}", f"{meter.measure(timeout=5):.6f}"])
        ap.sleep(0.2)

lines = path.read_text(encoding="utf-8").splitlines()
ap.log(len(lines) - 1, "readings written to", path)
''',

    "Multimeter - change what it measures": r'''import ampersift as ap

meter = ap.add_device("meter", simulated=True, connect=True)
ap.log("this model measures:", ", ".join(meter.functions))
ap.log("now:", meter.function, "=", meter.measure(timeout=5))

for function in ("VOLT:AC", "RES", "VOLT:DC"):
    meter.set_function(function)               # and a range: set_function("VOLT:DC", "5")
    ap.wait_until(lambda: meter.function == function, timeout=5)
    ap.log(f"{function:<8} -> {meter.measure(timeout=5):.5g}")
''',

    "Attenuator - set channels and read them back": r'''import ampersift as ap

att = ap.add_device("attenuator", simulated=True, connect=True)
ap.log(att.channel_count, "channels")

att.set_all(0)                                 # every channel, dB
ap.log("channel 1 took", att.set(1, 10.3), "dB (snapped to the model's step)")
ap.log("several at once:", att.set_many({2: 20, 3: 31.5}))
ap.wait_until(lambda: att.get()[:3] == [10.25, 20.0, 31.5] or att.get()[:3] == [10.5, 20.0, 31.5], timeout=3)
ap.log("read back:", att.get())

try:
    att.set(att.channel_count + 1, 5)
except ap.DeviceError as exc:
    ap.log("refused:", exc.message, level="warning")
''',

    "Attenuator - step the loss and read a meter": r'''import ampersift as ap

att = ap.add_device("attenuator", simulated=True, connect=True)
meter = ap.add_device("meter", simulated=True, connect=True)

ap.log("loss     reading")
for db in (0, 10, 20, 30):
    att.set_all(db)
    ap.sleep(0.5)                              # let the link settle
    ap.log(f"{db:3d} dB   {meter.measure(timeout=5):.5f} {ap.channels(source=meter)[0].unit}")
att.set_all(0)
''',

    "Chamber - setpoint, start and read the temperature": r'''import ampersift as ap

chamber = ap.add_device("chamber", simulated=True, connect=True)
ap.log(f"the chamber is at {chamber.temperature():.1f} C, setpoint {chamber.setpoint}, running: {chamber.status()['running']}")

chamber.set_setpoint(35.0)                     # a stopped chamber stays stopped...
ap.log("setpoint written, running:", chamber.status()["running"])
chamber.start()                                # ...only start() starts it
try:
    for _ in range(3):
        ap.sleep(1)
        ap.log(f"{chamber.temperature():.2f} C  (setpoint {chamber.setpoint} C)")
    # on a real chamber: ap.wait_until(lambda: abs(chamber.temperature() - 35) < 0.5, timeout=3600, raise_on_timeout=True)
finally:
    chamber.stop()
    ap.log("chamber stopped")
''',
}

UNTIL_STOPPED: frozenset = frozenset()
NEEDS_WINDOW: frozenset = frozenset()
