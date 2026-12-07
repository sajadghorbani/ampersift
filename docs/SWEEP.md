# Sweep

The **Sweep** card (formerly *Voltage Control*) steps, ramps and repeats **anything that can be swept** and shows the program as a chart
while it runs: a supply's voltage or current limit, the attenuation of an RF attenuator channel (or of all channels), a climate
chamber's temperature. What it drives is chosen in the card's `⋮` menu ▸ *Device* (one entry per device, and one per thing to sweep on a supply or an attenuator); the
program, its range checks, its text syntax and its chart follow the quantity.

Code: `app/devices/sweep.py` (engine, Qt-free), `app/devices/sweep_targets.py` (what can be swept), `app/ui/panels/sweep.py` (the card),
tests `tests/test_sweep.py` (engine), `tests/test_sweep_targets.py` (targets and the card on every kind), `tests/test_sweep_panel.py` and
`tests/test_sweep_clean_view.py` (the card on a PPK2 voltage).

## What can be swept

| Source | Target (`<source id>\|<key>`) | Unit, range | Resolution | Ramp | Reads back | "off" end action |
|---|---|---|---|---|---|---|
| PPK2 (Source Voltage mode) | `voltage` | V, 0.8-5 | 1 mV | smooth | - | switch the DUT supply off |
| Otii Arc | `voltage` | V, 0.5-5 | 1 mV | smooth | - | switch the output off |
| Power supply (OWON, Korad, ETP) | `voltage` | V, 0 to the model's limit | 1 mV | smooth | - | switch the output off (not on an ETP: no output switch) |
| Power supply | `current` (current limit) | A, 0 to the model's limit | 1 mA | smooth | - | switch the output off (not on an ETP) |
| RC4DAT / RC8DAT attenuator | `att:<n>` (channel n), `att:all` | dB, 0 to the model's range | the model's step (0.25 dB; 0.05 dB below 105 dB on the 120H) | smooth | yes (the channel) | not possible |
| Vötsch VT 4002 chamber | `temperature` (setpoint) | °C, the configured limits (-40 to 180) | 0.1 °C | coarse | yes (the actual temperature) | stop the chamber |

A PPK2 in Ampere Meter mode is listed but cannot run (the card says so and offers *Switch to Source mode*).

Values are held as integers in **thousandths of the unit** (mV, mA, m°C, mdB), so programs stay exact and old voltage programs
(`Segment.mv`) are the same numbers.

## The program text

A program is a list of steps - a value and a duration - with options, in one line, in a table or on the chart. The same words work for every
quantity; only the value's unit changes.

```
2V 200min, 3V 10min, 1V 10s                          voltage (3V, 2.5 V, 3300mV; a bare number up to 6 is volts)
0.5A 10s, 250 mA 10s, ramp 2A 5min                   current limit (0.5A, 250 mA; a bare number up to 20 is amps)
0 dB 30s, 12.5 dB 30s, ramp 40 dB 2min, 63 dB 20s    attenuation (12.5 dB or 12.5)
25C 10min, ramp 85C 45min, 85C 1h, -20C 90min         temperature (85C, -20 °C, 22.5)
```

* durations: `250ms`, `10s`, `5min`, `1h30m`, `1.5h`, `2 days`; separators `,` `;` `->` `then` `and`; `for`, `over`, `in`, `:` or `@` may
  stand between value and duration.
* `ramp <value> <duration>` slides linearly from the previous step's value to this one over the duration.
* `repeat 5`, `x5`, `5x`, `repeat forever`; end actions `then off` (also `then stop`), `then return` (to the first value), `then keep`.
* only for a quantity that reads back (the chamber): `settle 1C` makes a constant step wait until the device reports a value within 1 °C
  before its hold time starts (program time stands still meanwhile); `settle timeout 30min` gives up (the run ends with an error that names the
  step and the last reading); `settle off`.

## How a ramp is cut into steps

A ramp is a series of small steps, each sent as a command:

* **smooth** (supplies, attenuator): steps of at least the device's resolution (10 mV, 10 mA, one attenuator step), no faster than every
  100 ms (250 ms for the current limit and the attenuator) - a ramp never asks more of the link than that.
* **coarse** (chamber): steps of at most 0.5 K at least every 10 s - the chamber's own control loop is slow.

A ramp in the first step of a device that reads back starts from what the device has (the chamber's actual temperature); otherwise the first
step simply jumps.

## Running

* **Run / Pause / Stop** and *start at step N*; the program is timed by its own thread, so a busy UI cannot make a step late.
* Before the first run on a target in a session the card asks, naming the device, its limits and what will happen.
* It refuses when the device is not connected, a PPK2 is in Ampere Meter mode, a step is outside the device's range or the end action is
  not possible for the device. It never switches an output on and never starts a chamber by itself.
* A device that reads back draws what it really has as a dashed line over the program; the readout at the top right shows the value last set
  (and "actual …" beside it), "· off" when a supply's output is switched off, "mixed" when the channels of an attenuator differ.
* The card is the same clean view as Voltage Control had: the readout, the chart, **Run / Pause / Stop** and **Config** (the program dialog: steps as
  text and table, repeat, end action, saved programs, time axis of the chart).
* Every step is an event on the charts (a ramp is marked every few steps) and the supply-voltage steps are remembered for the energy figures
  (see [RECORDING_FORMAT.md](RECORDING_FORMAT.md)).

## Saved programs, old layouts

* Programs are kept per quantity: switching the target from a voltage to an attenuation brings that quantity's last program (or a starting
  one) and switching back restores the voltage program. *Programs ▸ My programs* lists the saved programs of the shown quantity
  (voltage programs under `voltage_programs` as before, the others under `sweep_<quantity>_programs`); examples are built in for each quantity.
* Layouts and sessions saved with *Voltage Control* open as *Sweep*: panel type `voltage` is an alias of `sweep`, a tab preset `voltage`
  of the `sweep` preset, a saved `source` means that source's first target, and a program stored with `mv` values (or a chamber program with
  `c` values in °C) is read as it was. The *Temperature Chamber Control* card is unchanged; the chamber is a Sweep target too.
* `app/devices/voltage_program.py` keeps the voltage-only names (`Segment.mv`, `VoltageRunner`, `parse_text`) for scripts.

## Scripting

Every new feature must also be exposed to scripting ([SCRIPTING.md](SCRIPTING.md)). The engine is the same one scripts use:
`ampersift.sweep.targets()` lists `sweep_targets.list_targets`, `ampersift.sweep.parse(text, target)` / `ampersift.sweep.program(...)` build a
program and `ampersift.sweep.run(target, program)` runs it through `SweepRunner` and `SweepTarget.apply` / `finish` - so a **new sweep target**
(a quantity in `sweep_targets._targets_of`) is listed and runnable from a script without further work, but still needs its row in
[SCRIPTING.md](SCRIPTING.md) (its `param` key) and a case in `tests/test_scripting.py` (`test_the_sweep_lists_targets_parses_programs_and_runs_them`).
A new rule the card enforces (a refusal, an end action) belongs in `sweep.run` as well, so that a script is refused the same way.

## Status

Verified against simulated devices only (see [HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md)): the supplies, the attenuator, the Arc and the
chamber were not available. The engine's timing, ramps, waiting and end actions are covered by `tests/test_sweep.py`.
