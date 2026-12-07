# Scripting

Ampersift runs **Python scripts inside the application**. *Tools ▸ Scripts* opens a tab with an editor (syntax highlighting, line
numbers) and a console; a script does `import ampersift` and drives the application with it: sources and instruments, scopes, sweeps,
recording, markers, exports, the tabs of the window.

> **Rule: every new feature must also be exposed to scripting - through the `ampersift` module, with documentation and a test.**
> A feature that exists only in a dialog or a card cannot be automated, repeated on a bench or run overnight. When you add a device,
> a manager or context method, a scope command, a card or a setting: expose it in `app/scripting/` (the facade, the thin layer
> that calls the same manager / context / storage methods the UI calls - never a second copy of the logic), add it to
> `app/scripting/coverage.py`, describe it in this file and test it in `tests/test_scripting*.py`.
> `tests/test_scripting_coverage.py` fails when a public method of `SourceManager` or `AppContext`, a scope command, a kind of source or
> a public name of the module is not covered, waived with a reason, or documented here - the message says which. See
> [Adding a feature](#adding-a-feature-the-checklist).

Code: `app/scripting/` (`runtime.py` the thread, stop token and output, `api.py` the `ampersift` module and the modules it gathers,
`host.py` the GUI-thread link, `coverage.py`, `examples/`), `app/ui/panels/scripts.py` (the card), `app/ui/script_editor.py` (the
editor, the highlighter, the console); tests `tests/test_scripting.py` (runtime and facade against simulated devices),
`tests/test_scripting_ui.py` (the tab), `tests/test_scripting_coverage.py` (the rule).

## Running a script without the window

`python -m app --run script.py [arguments]` runs the same scripts with no window at all - from a terminal, a scheduled task or a CI job:

```bash
python -m app --run measure.py                       # the saved sources
python -m app --simulate --run measure.py 3.3 --fast # the demo sources; "3.3" and "--fast" are the script's arguments (ap.args())
python -m app --config-dir ci-config --timeout 600 --run nightly.py
python -m app --simulate --report result.xml --run check.py    # JUnit XML of the cases the script recorded (ap.report); exit code 3 when one failed
python -m app --metrics --mqtt broker.lan --run soak.py        # publish to Prometheus and MQTT while the script runs (ap.publish)
python -m app --serve --record rig --reconnect                 # no window, no script: record in daily recordings and reconnect failed sources (ap.unattended)
```

The exit code says how it ended: 0 the script returned (or `sys.exit(0)`), 1 it raised (the traceback is on stderr), 2 the command line or
the script file is wrong (a syntax error is found before anything starts), 3 the script returned but a test case it recorded did not pass (`ap.report`), 124 `--timeout` ran out (the script was stopped), 130 Ctrl+C (the
script is asked to stop; a second Ctrl+C ends the process). Everything printed, `ap.log` included, goes to stdout; failures and the notes
(`wrote ...`) to stderr. The options of the application come *before* `--run`; `ap.args()` gives `[script path, argument, ...]`. The calls that need
the window - `ampersift.workspace`, `workspace.eye` ... - raise `ScriptError` there; the devices, channels, events, sweeps, recordings,
exports, `ampersift.eye` and the rest work as in the Scripts tab. Sources the script adds are saved in the configuration like in the application:
use `--config-dir` for a run that must not touch yours.

## Quick start

1. **Tools ▸ Scripts** (a *Scripts* tab opens; it is also in *Tabs ▸ Open tab* and *View ▸ Add panel ▸ Scripting*).
2. Pick a sample from **Examples ▾** - they add *simulated* devices, so they run without hardware - or write your own:

```python
import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)     # ap.scope("My scope") for one you added in the sidebar
scope.trigger(source="CH1", edge="rise", level=1.5)
scope.run()
frame = scope.wait_frame(timeout=5)
ap.log("peak to peak", scope.measure("CH1", ["pk2pk"])["pk2pk"], "V")
```

3. **▶ Run** (`F5`). The output appears in the console; **■ Stop** (`Shift+F5`) ends the script.

## The editor

| | |
|---|---|
| Highlighting | Python: keywords, built-ins, constants, strings (prefixes, triple quotes over several lines, `{...}` in f-strings), numbers, comments, decorators, `def` / `class` names, `self`, and `ampersift` itself; colours are `theme.SYN` on the application's dark theme |
| Editing | line numbers, auto-indent (four spaces, one more after a `:`), `Tab` / `Shift+Tab` indent and dedent the selection, `Backspace` in indentation removes one level, `Ctrl+/` comments or uncomments, matching bracket and current line highlight, `Ctrl+F` find (`Enter` next, `Shift+Enter` previous, `Esc` close) |
| Zoom | `Ctrl+wheel`, `Ctrl+plus`, `Ctrl+minus`, `Ctrl+0`; *Console ▾ ▸ Larger / Smaller text* |
| Files | **New**, **Open…** (`Ctrl+Shift+O`), **Save** (`Ctrl+S`), **Save as…** (`Ctrl+Shift+S`); `.py` files, UTF-8; the dialogs start in `<config dir>/scripts` |
| Unsaved changes | the title shows `*`; replacing the text, closing the card or its tab, or choosing another layout for the tab asks first |
| Saved with the layout | the text (up to 2 million characters), the file path, whether it was modified, the zoom, the split between editor and console and *clear the console when a script starts*: the script is where you left it after a restart |
| Console | standard output, standard error (red) and the application's notes (dim); a click on a traceback line (`File "...", line 12`) selects that line in the editor; `Console ▾` clears it or sets whether a run clears it |
| Errors | a script that fails ends with the traceback of *its* frames and the line it failed at is marked in the editor and the gutter |

## How a script runs

* **On a thread of its own.** The interface stays responsive and acquisition is untouched. Calls that touch widgets or Qt signals
  (adding a device, the workspace functions) are run on the GUI thread for you; the script waits for them. `ampersift.call_gui(fn, *args)`
  does the same for code of your own.
* **Stop.** `ScriptStopped` is raised **once** in the script at its next `ampersift` call, `ap.sleep()` or `ap.wait_until()` - every
  call is a stop point - so `finally:` blocks and `except ap.ScriptStopped:` handlers that tidy up (switch a supply off) can still use
  `ampersift`. A script that calls none of them (`while True: pass`) is interrupted from outside after a second; one blocked in a long
  call (a device, the network) stops when the call returns; one that swallows the exception is interrupted again ten seconds later.
  `ap.stopped()` is true from the moment Stop is pressed, for loops that prefer `while not ap.stopped():`.
* **Output.** `print`, `sys.stderr`, `logging` and `ap.log()` go to the console. `input()` is not available. Threads you start yourself
  print to the application's own console; start them with `ap.thread(fn, ...)` and they belong to the script (output, stop).
* **Files.** The folder of a saved script is on `sys.path` while it runs (`import helper` finds `helper.py` next to it);
  `ap.script_path()` / `ap.script_dir()`. Paths the `ampersift` calls write or read follow the [path rules](#conventions) - in particular a
  relative path is *not* relative to the process's working directory, which for the installed application is arbitrary, and
  Python's own `open("data.csv")` is: use `ap.resolve_path("data.csv")` for the same place.
* **Ending.** Sweeps the script started are stopped when it ends (`detach=True` keeps one running); its threads are asked to stop; closing
  the window stops every script first. Scripts are in-process: they run with the rights of the application and can do anything Python
  can - run only scripts you trust.
* **Devices keep their state.** A script that sets a supply voltage leaves it there when it ends: switch outputs off yourself (`finally:`).
* **Portable exe.** A script can import what the exe contains - the application's own modules and what they import (numpy, pyserial, the
  standard-library modules they use); other packages need the application to be run from a Python that has them (`python -m app`).

## Conventions

| | |
|---|---|
| Units | volts, amperes, watts, ohms for a meter's function, dB, °C, seconds, hertz; a PPK2's current in **amperes** (the interface shows µA) |
| Time | seconds on the **session timeline** - the clock of the charts and recordings; `ap.now()` is the present. A channel window's times are relative to now (`[-10, 0]`) |
| Names | a device by its name (`"PPK A"`), its id (`"ppk2-1a2b3c"`) or the handle; case does not matter if it is unambiguous |
| Errors | `ScriptError` (a mistake in the call: unknown setting, no such tab, a window that is not there), `DeviceError` (the device refused or is not connected; `.message`, `.hint`), `TimeoutError` (a wait ran out), `ScriptStopped` (Stop). Tracebacks name them `ampersift.DeviceError` |
| Simulated | `simulated=True` makes a device that needs no hardware; every kind has one |
| Paths | a path is a `str` or a `pathlib.Path`; `~` is the home folder. A **relative** path is taken from the folder of the script when it was saved (`ap.script_dir()`), else from `<config dir>/scripts` (where the editor's dialogs start; `%APPDATA%\ippk\scripts` on Windows) - never from the working directory of the process. A file that is written gets the folders above it made; one that cannot be written (a file where a folder should be, no permission, a name the system refuses) raises `ScriptError` with the full path and the reason. The console notes each file written (`wrote C:\...`, dim; the first 20 of a script) |

## Runtime

| Call | |
|---|---|
| `ap.log(*args, sep=" ", level="info")` | print a line with the time; `level="warning"` / `"error"` writes to the error stream |
| `ap.sleep(seconds)` | wait; Stop ends the wait |
| `ap.wait_until(predicate, timeout=None, interval=0.05, raise_on_timeout=False, what="")` | call `predicate()` until it is true; returns its value, or `False` after `timeout` (or raises `TimeoutError`) |
| `ap.auto_connect(enabled=None, timeout=None)` | whether a call that needs a connected device connects it first (default on); returns the value in force, see [Connections](#connections) |
| `ap.stopped()` | true once Stop was pressed |
| `ap.checkpoint()` | raise `ScriptStopped` if Stop was pressed: a stop point for a long loop that calls nothing else |
| `ap.thread(fn, *args, name=None)` | start `fn(*args)` on a thread that belongs to the script; returns the thread |
| `ap.now()` | the session time now, in seconds |
| `ap.status(text)` | show a status message in the application |
| `ap.script_path()`, `ap.script_dir()` | the file of the running script ("" if never saved) and its folder |
| `ap.args()` | the command line of the script: `[script path, argument, ...]` - the arguments given after the script in `python -m app --run script.py a b` ([Running a script without the window](#running-a-script-without-the-window)); just `[path]` in the Scripts tab |
| `ap.resolve_path(path)` | the absolute path a call takes `path` to mean (`~` expanded, a relative one from the script's folder or `<config dir>/scripts`); nothing is created |
| `ap.API_VERSION`, `ap.__version__` | the version of this interface and of the application |
| `ap.context()`, `ap.manager()`, `ap.call_gui(fn, *args)` | raw access, see [Raw access](#raw-access) |

## Devices

`ap.devices(kind=None)` lists the sources as handles, `ap.device(name)` finds one, and a typed accessor returns the one called `name` (or
the only one) as the class of its kind: `ap.ppk2()`, `ap.otii()`, `ap.uart()`, `ap.meter()`, `ap.psu()`, `ap.attenuator()`,
`ap.chamber()`, `ap.scope()`, `ap.luxprobe()`. None, or several without a name, is a `DeviceError` that says so; a name that is not found lists the devices
there are.

### Connections

A source added in the sidebar or by `ap.add_device` is **not connected** until something connects it. A script has full control over that:

* **A call that needs the device connects it first** (*auto-connect*, on by default): every command, and every call that reads the
  instrument live or waits for data from it. It waits for the device to run (10 s by default; a Stop point), and raises `DeviceError` with
  the device's own reason and hint if it cannot connect (a port that does not exist, a cable that is out, a timeout). A reading call that
  connected the device also waits a few seconds for its first value, so `psu.voltage()` is not `None` straight after. **Connecting only
  reads: it never switches an output** - a supply's output, a PPK2's DUT supply and a chamber change only when you call `output()`, `power()`
  or `start()`.
* **A call that looks at what is known, or saves settings, never connects**: `state`, `connected`, `info()`, `errors()`, `spec`, `params`,
  `channels()`, `channel()`, `latest()`, `status()` (the last state read; `{}` before a connection), the scope's `settings()`, `set()`,
  `channel_settings()`, `timebase()`, `trigger()` (saved, applied when the scope connects) and `frame()`, statistics, peaks and activity of
  the retained samples, the UART's `lines()`, `tail()`, `mark()`, `fields()`, a channel's `latest()`, `window()`, `values()`, `stats()`
  (also `ap.read()`, `ap.channels()`), the exports and the other namespaces.
* **Strict mode**: `ap.auto_connect(False)` turns auto-connect off for the rest of the script - a call that needs the device then raises
  `DeviceError("... is not connected.", "Call connect() on the device (device.connect(), or ap.connect_all()) first, or let calls connect
  it with ap.auto_connect(True).")` - `ap.auto_connect(True)` turns it on again, `ap.auto_connect()` tells which it is, and
  `ap.auto_connect(timeout=30)` sets how long a call waits for a device. The choice belongs to the running script (and its `ap.thread`s) and
  ends with it; the next script starts with auto-connect on.
* **Explicit control**: `device.connect(wait=True, timeout=10.0)`, `device.disconnect()`, `device.reconnect()`, `ap.connect_all()`,
  `ap.disconnect_all()` and `ap.add_device(..., connect=True)`.

| Connects first | Never connects |
|---|---|
| `PowerSource`: `current()`, `set_voltage()`, `power()` | `mode`, `voltage()` (the last set), `stats()`, `peaks()`, `activity()` |
| `Uart`: `wait_for()` | `mark()`, `lines()`, `tail()`, `fields()` |
| `Meter`: `set_function()`, `set_speed()`, `read()`, `measure()` | `functions`, `function` |
| `PowerSupply`: `set_voltage()`, `set_current_limit()`, `output()`, `voltage()`, `current()`, `power()` | `status()`, `max_voltage`, `max_current`, `has_output_switch` |
| `Attenuator`: `set()`, `set_all()`, `set_many()`, `get()` | `status()`, `channel_count` |
| `Chamber`: `temperature()`, `set_setpoint()`, `start()`, `stop()`, `quit_error()` | `status()`, `setpoint` |
| `Scope`: `multi()`, `reference_output()`, `run()`, `stop()`, `single()`, `force()`, `autoset()`, `calibrate()`, `read_flash()`, `wait_frame()`, `capture()`, `measure(hardware=True)` | `status()`, `settings()`, `hardware`, `set()`, `channel_settings()`, `timebase()`, `trigger()`, `frame()`, `measure()` of a frame |
| `LuxProbe`: `value()`, `wait_for()`, `wait_change()`, `frame()`, `snapshot()`, `teach()`, `controls()`, `set_controls()` | `status()`, `properties()`, `regions()`, `profile()`, `set_profile()`, `save_profile()`, `load_profile()`, `set_corners()`, `add_region()`, `set_region()`, `remove_region()` (saved, used when the probe connects) |
| `Channel.wait()`, `sweep.run()` (the device it drives) | `Channel.latest()` and the rest of `Channel`, `ap.read()` |
| | every `Device`: `info()`, `errors()`, `channels()`, `channel()`, `latest()`, `configure()`, `rename()`, `remove()` |

```python
import ampersift as ap

usb = ap.scope("USBscope50")                      # in the sidebar, not connected
usb.trigger(source="CH1", edge="rise", level=1.0, sweep="normal")      # saved; applied when it connects
usb.single()                                      # a command: connects the scope, then arms it
frame = usb.wait_frame(timeout=5)                 # the frame that single() brought
```

```python
import ampersift as ap

ap.auto_connect(False)                            # strict: nothing connects behind your back
ppk, psu = ap.ppk2("PPK A"), ap.psu("Bench PSU")
ap.connect_all(wait=True, timeout=15)             # or ppk.connect(); psu.connect(timeout=15)
psu.set_voltage(3.3)                              # without the line above: DeviceError("Bench PSU is not connected. Call connect() ...")
```

`configure(auto_connect=...)` is something else: the source's start-up flag (connect when the application starts).

| Call | |
|---|---|
| `ap.add_device(kind, name=None, simulated=False, connect=False, sim=None, reuse=False, **settings)` | add a source: `kind` is `ppk2`, `otii`, `uart`, `meter`, `psu`, `attenuator`, `chamber`, `scope`, `funcgen` (or `function generator`) or `luxprobe`; the keywords are the kind's settings (`port=`, `model=`, `host=`, `mode="source"` ...; an unknown one names the valid ones); `sim=` overrides the simulation's scenario (`sleep_ua`, `period_s`, `seed` ...). It appears in the sidebar; nothing is connected unless `connect=True`. A script that runs again and again passes `reuse=True`: a source of that kind that is already there is returned - settings untouched, connected when `connect=True` - instead of a second one being added; with a `name` it is the source of that name, without one the one with the default name (`"Sim Scope"`), else the first source of the kind that is simulated like the one asked for (a renamed one, or one left by earlier runs, is found) |
| `ap.remove_device(device)` | disconnect and delete it |
| `ap.connect_all(wait=False, timeout=10.0)`, `ap.disconnect_all()` | every source |

### Every device (`Device`)

| | |
|---|---|
| `spec`, `params` | the source's configuration (`SourceSpec`) and a copy of its settings |
| `name`, `kind_label`, `color`, `simulated`, `id` | identity |
| `state` | `idle`, `connecting`, `running`, `stalled`, `reconnecting`, `error`, `stopping` |
| `connected` | true while `running` or `stalled` |
| `info()` | `state`, `samples`, `lines`, `rate_hz`, `dropped`, `reconnects`, `last_error`, `notes` |
| `errors()` | this source's messages: `t`, `level`, `code`, `message`, `hint` |
| `connect(wait=True, timeout=10.0)` | connect; with `wait` it returns when the device runs and raises `DeviceError` with the reason if it cannot |
| `wait_connected(timeout=10.0)`, `disconnect()`, `reconnect()` | |
| `remove()` | disconnect and delete |
| `configure(name=None, color=None, auto_connect=None, auto_reconnect=None, **settings)`, `rename(name)` | change the source (a connected one is restarted); `auto_connect` / `auto_reconnect` are the source's start-up and reconnect flags |
| `channels()`, `channel(name)`, `latest()` | what it measures, see [Channels](#channels) |

Connecting only reads: it never switches an output. A device that cannot connect raises `DeviceError` (`.message`: *"Real could not connect: ..."*,
`.hint`) - also when it does not connect within `timeout` seconds. See [Connections](#connections) for what connects a device by itself.

### PPK2 and Otii Arc (`PowerSource`)

| | |
|---|---|
| `mode` | `"ampere"` or `"source"` |
| `current()` | the newest current, A |
| `stats(seconds=None, t0=None, t1=None)` | exact statistics of the last `seconds` of samples, or of `t0`..`t1` (all retained data by default): `mean`, `min`, `max`, `std` (A), `charge` (C), `energy` (J, or None without a known supply voltage), `duration`, `samples`, `lost`, `voltage`, `t0`, `t1` |
| `peaks(threshold=None, seconds=None, t0=None, t1=None, min_gap=0.0, min_duration=0.0)` | events above `threshold` A (a suggestion by default): `t`, `t_peak`, `end`, `peak`, `mean`, `charge`, `duration` |
| `activity(seconds=None, t0=None, t1=None, threshold=None)` | the Analysis card's sleep / active split: `threshold`, `summary` (`{name: (value, unit)}`) and `periods` |
| `set_voltage(volts, mark=True)`, `voltage()` | the supply voltage of the device under test (PPK2 in source mode: 0.8-5 V) and the one last set; an event on the charts unless `mark=False` |
| `power(on)` | switch the supply of the device under test on or off |

```python
ppk = ap.ppk2("PPK A")
ppk.set_voltage(3.3)                    # a PPK2 in Source Voltage mode (an ampere-mode PPK2 refuses, with the reason)
ap.sleep(5)
s = ppk.stats(seconds=5)
ap.log(f"mean {s['mean'] * 1e6:.1f} uA  charge {s['charge'] * 1e6:.0f} uC  energy {s['energy']} J")
for p in ppk.peaks(threshold=2e-3, seconds=5):
    ap.log(f"peak {p['peak'] * 1e3:.2f} mA at {p['t']:.3f} s for {p['duration'] * 1e3:.1f} ms")
```

### UART (`Uart`)

The application only listens to a UART: it never writes to one.

| | |
|---|---|
| `mark()` | a position in the log: pass it as `since` to see only what comes after |
| `lines(since=None, n=None, notices=False)` | the lines (`Line`: `seq`, `t`, `source`, `text`, `flags`, `notice`), oldest first; `n` keeps the newest; `notices` adds the application's connect / disconnect notices |
| `tail(n=20)` | the text of the newest `n` lines |
| `wait_for(pattern, timeout=10.0, regex=False, since=None)` | wait for a line containing `pattern` among those that arrive from now on (or from `since`); returns the `Line`, raises `TimeoutError` |
| `fields()` | the numbers found in the lines (`temp=23.5`, JSON, CSV): the newest value of each field |

### Multimeter (`Meter`)

`functions` (the model's measuring functions), `function`, `set_function(function, range="AUTO")`, `set_speed("F" | "M" | "L")`,
`read()` (the newest reading), `measure(timeout=5.0)` (the next one).

### Power supply (`PowerSupply`)

| | |
|---|---|
| `max_voltage`, `max_current`, `has_output_switch` | the model's limits; the ETP supplies have no output switch |
| `status()` | the last settings read: `vset`, `iset`, `output` ... |
| `set_voltage(volts, mark=True)`, `set_current_limit(amps, mark=True)` | setpoints (0 .. the model's maximum); returns what was taken |
| `output(on=True)` | switch the output (a supply without a switch refuses, with the reason) |
| `voltage()`, `current()`, `power()` | what the supply measures at its output |

```python
psu = ap.psu("Bench PSU")
try:
    psu.set_current_limit(0.2)
    psu.set_voltage(3.3)
    psu.output(True)
    ap.wait_until(lambda: psu.voltage() and psu.voltage() > 3.2, timeout=5, raise_on_timeout=True, what="the output")
    ...                                   # the measurement
finally:
    psu.output(False)                     # also when Stop is pressed
```

### RF attenuator (`Attenuator`)

Channels are numbered from 1. `channel_count`, `status()` (`att`, `channels`, `max_db`, `step_db`, `model`), `set(channel, db)`,
`set_all(db)`, `set_many({1: 10, 2: 20.5})` (one command), `get()` (dB of every channel). Each returns the value the device took.

### Function generator (`FuncGen`)

A UNI-T UTG932E (two channels, numbered from 1; `ap.funcgen()` picks it, `ap.add_device("funcgen", ...)` adds one). Connecting only reads - no
output is switched on except by `output(channel, True)` or `set(channel, ..., output=True)`. `status()` (`channels`, `system`, `info`, as last read),
`channel_count`, `channel(n)` (the settings of one channel as last read), `set(channel, mark=True, **settings)` (any number of settings in one go,
returns what the generator reports for them - it may limit a value), `output(channel, on=True)`, `outputs_off()`, `system(**settings)`,
`counter(timeout=5)` (the frequency counter's reading in Hz) and `reset()` (factory settings: every output goes off). `ap.funcgen_settings()` lists
the settings `set` takes: `wave` (`sine`, `square`, `pulse`, `ramp`, `arb`, `noise`, `dc`), `frequency` (Hz), `amplitude` (in the channel's
`amp_unit`: `vpp`, `vrms` or `dbm`), `offset`, `high`, `low`, `phase`, `duty`, `symmetry`, `rise`, `fall`, `load` (Ω, 10000 = high Z), `invert`,
`sync`, `limit_enabled` / `limit_low` / `limit_high`, `arb_index` / `arb_source`, and the modulation and sweep: `mode` (`continue`, `am`, `fm`,
`pm`, `fsk`, `line`, `log`), `mod_wave`, `mod_frequency`, `mod_depth`, `fm_deviation`, `pm_deviation`, `fsk_hop`, `sweep_start`, `sweep_stop`,
`sweep_time`. `system` takes `phase_mode`, `counter`, `lock`, `beep`, `brightness`, `sleep`. A value outside what the generator can do is refused
with the reason (`DeviceError`) before anything is sent. Switching an output, and changing the waveform or frequency of a running channel, are
events (`mark=False` leaves them out). The *Function Generator* card (`ap.workspace.panel("funcgen")`) shows and sets the same things.

```python
import ampersift as ap

gen = ap.funcgen()
gen.set(1, wave="square", frequency=1000, amplitude=3.3, offset=1.65, duty=50)   # a 0 .. 3.3 V clock; nothing is output yet
gen.output(1, True)
ap.sleep(5)
gen.set(1, frequency=2000)
gen.outputs_off()
```

### Climate chamber (`Chamber`)

`status()` (`setpoint`, `actual`, `running`, `error`, `error_text`), `temperature()`, `setpoint`, `set_setpoint(celsius)` (a stopped chamber
stays stopped), `start()`, `stop()`, `quit_error()` (acknowledge the alarm).

### Oscilloscope (`Scope`)

OWON VDS1022, Hantek 6022, Elan USBscope50 and Tektronix DPO4034 behind one interface; `hardware` says what the model has (`channels`,
`ranges`, `rates`, `couplings`, `trigger_modes`, `multi_modes` ...) and a setting it cannot do is refused with the reasons.

| | |
|---|---|
| `status()` | `run`, `settings`, `triggered`, `status` (trig'd / auto / wait / stop / roll), `fps`, `sample_rate`, `roll`, `frames`, `seq`, `busy`, `connected` |
| `settings()` | the settings in force (`ScopeSettings.to_dict()`: `channels`, `timebase_s`, `trigger`, `multi` ...) |
| `set(**changes)` | change settings as a partial settings dict - `set(timebase_s=1e-3)`, `set(sample_rate=1e6)`, `set(channels={"CH1": {"range_v": 5}})` - also while disconnected (applied on connect); returns the settings in force |
| `channel_settings(channel="CH1", **fields)` | `enabled`, `coupling`, `probe`, `range_v`, `offset`, `invert`, `label`, `bandwidth` |
| `timebase(per_div=None, frame=None, sample_rate=None)` | exactly one of them |
| `trigger(source=None, mode=None, edge=None, level=None, level_low=None, position=None, sweep=None, holdoff=None, width=None, compare=None)` | only what is given changes; `level` in V at the probe tip, `edge` `"rise"` / `"fall"`, `sweep` `"auto"` / `"normal"` / `"once"` |
| `multi(mode)` | the MULTI port / reference output mode of the hardware: `trigger_out`, `trigger_in`, `out_low`, `out_high`, `comp_off`, `comp_on` |
| `reference_output(on=True)` | the USBscope50's 1 kHz reference (COMP) square wave on or off |
| `run()`, `stop()`, `single()`, `force()` | run control |
| `autoset()` | the scope chooses ranges, timebase and trigger; returns the settings it chose |
| `calibrate()` | the zero calibration (probes disconnected, up to minutes): call it deliberately |
| `read_flash()` | the scope's flash contents (read only) |
| `frame()` | the newest `ScopeFrame` (`channels` = volts per channel as numpy arrays, `sample_rate`, `trigger_index`, `triggered`, `t_ns`, `times_s()`), or None |
| `wait_frame(timeout=5.0, triggered=None)` | a frame that arrives from now on - or arrived since the last `run()`, `single()`, `force()` or `autoset()`, so `single()` then `wait_frame()` never misses it - (a triggered one with `triggered=True`); `TimeoutError` |
| `capture(n=1, timeout=10.0)` | the next `n` frames |
| `eye(n=20, channel="CH1", bit_rate=None, ui=2, timeout=10.0, **options)` | capture `n` frames and return their eye diagram, an `Eye` - see [Eye diagrams](#eye-diagrams) |
| `measure(channel="CH1", kinds=None, frame=None, hardware=False)` | `freq`, `period`, `pk2pk`, `amplitude`, `mean`, `rms`, `max`, `min` ... of a frame (the newest by default); `hardware=True` asks scopes that measure themselves |

```python
usb = ap.scope("USBscope50")
usb.reference_output(True)                         # the COMP pin: 1 kHz square wave
usb.channel_settings("CH1", range_v=6.0)
usb.trigger(source="CH1", edge="rise", level=1.0, sweep="normal")
usb.single()
frame = usb.wait_frame(timeout=3, triggered=True)
ap.log(usb.measure("CH1", ["freq", "pk2pk"], frame=frame))
ap.export.frame(frame, "comp.csv")                  # next to the saved script (else <config dir>/scripts); the console says where
```

**Your own scope instead of a simulated one.** The examples make a simulated scope so that they run anywhere; the window examples that use a
scope start with `SCOPE = ""` - put the name of your scope there and the same script runs on the instrument. By hand:

```python
scope = ap.scope("USBscope50")           # the one in the sidebar (ap.devices("scope") lists them); ap.scope() when there is only one
scope.run()                              # connects it first when it is not connected (see Connections)

# not in the sidebar yet: add it once - reuse=True finds it again at the next run instead of adding a second one
scope = ap.add_device("scope", name="USBscope50", model="usbscope50", reuse=True)
```

`model` is `vds1022`, `vds1022i`, `hantek6022be`, `hantek6022bl`, `usbscope50` or `dpo4034`; a USBscope50 is found by its USB id, a Hantek
takes `firmware=` (the firmware file or a folder to search), a Tektronix `resource=` (the VISA string; on Ethernet
`resource="TCPIP0::<ip address>::INSTR"`, which needs `pip install pyvisa pyvisa-py`) - the settings of the scope card, where a DPO4034 has an
*IP address* field and a *Test* button.
Things that differ from a simulated scope:
only one program can hold the USB / serial port (close the vendor software first); `scope.hardware` says which channels, ranges and rates the
model has - a USBscope50 has `CH1` only, so a script that loops over `frame.channels` works on every model where `frame.channels["CH2"]` does not;
and what the script sets (ranges, trigger, `reference_output`, `multi`) is written to the real instrument.

### Scope automation (`ap.scopetest`)

The things a bench or production test of a signal does over and over, as calls. The measurements are those of `scope.measure` and the Oscilloscope card
- `freq`, `period`, `pk2pk`, `amplitude`, `max`, `min`, `top`, `base`, `mean`, `cycle_mean`, `rms`, `cycle_rms`, `ac_rms`, `pos_duty`, `neg_duty`, `pos_width`,
`neg_width`, `rise`, `fall`, `overshoot`, `preshoot` (V, s, Hz, %) - and `source` is an oscilloscope (a device, its name or id) or frames you already
have (a `ScopeFrame` or a list: nothing is captured). The *Scope Limit Test* card (*Add panel ▸ Instruments and control*) does the limit test live.

| Call | |
|---|---|
| `scopetest.check(source, limits, channel="CH1", frames=1, timeout=10.0, each=True)` | does the signal keep to the limits? `limits` are tuples `("freq", 990, 1010)` (`None` leaves a bound out; `("CH2", "rms", None, 0.5)` names the channel), dicts `{"kind": "pk2pk", "min": 3.0}` or one dict `{"freq": (990, 1010), "pk2pk": (3.0, None)}`. With `each` a limit holds when it held in every one of `frames` frames, else when the mean does. Returns `passed`, `frames`, `failed` (labels) and `results` per limit: `channel`, `kind`, `label`, `unit`, `low`, `high`, `value` (mean), `min`, `max`, `std`, `passed`, `margin` (worst distance to a bound; negative outside), `fails`, `reason` |
| `scopetest.stats(source, kinds=None, channel="CH1", frames=10, timeout=10.0)` | `{kind: {"n", "mean", "std", "min", "max", "unit"}}` over `frames` frames (default measurements `freq`, `period`, `pk2pk`, `amplitude`, `mean`, `rms`); a frame where one does not apply (no edges) is left out of its `n` |
| `scopetest.sweep(scope, setting, values, kinds=None, channel="CH1", frames=3, settle=0.3, limits=None, restore=True, timeout=10.0)` | step a setting - `"timebase"` (s per frame), `"per_div"`, `"sample_rate"`, `"trigger_level"` or, of `channel`, `"range"`, `"offset"`, `"coupling"`, `"probe"`, `"bandwidth"` - through `values`; after each change wait `settle` s, capture `frames` and measure. A list with one dict per value: `value`, `frames`, `measurements` (as `stats`) and, with `limits`, `passed` / `failed`. The scope is run if it was stopped and, with `restore`, the setting and the run state are put back at the end, however it ends |
| `scopetest.log(source, path, kinds=None, channel="CH1", interval=1.0, duration=None, count=None, limits=None, timeout=10.0)` | a CSV file of a measurement every `interval` s - `time_s`, `epoch_s`, a column per measurement (empty when it does not apply) and, with `limits`, `pass` (1 / 0) - until `duration` s or `count` rows, or until Stop; complete up to the last row whatever happens; returns the rows |

| `scopetest.make_mask(reference=None, channel="CH1", frames=10, tolerance=0.1, time_tolerance=0.0, relative=0.0, sigma=None, upper=None, lower=None, keepout=(), t0=None, t1=None, high=None, low=None, name=None, timeout=10.0)` | a **waveform mask**: an upper and a lower limit curve over time (volts against seconds from the trigger point) and optionally keep-out areas the waveform must not enter. From a golden waveform: `reference` is a scope (`frames` of it are captured and averaged) or frames you have, widened by `tolerance` V, by `relative` of its peak to peak, by `sigma` standard deviations of the frames and, in time, by `time_tolerance` s (the waveform may be that early or late). From limit curves: `upper` / `lower` as `[(t, volts), ...]`. From a band: `low` / `high` V between `t0` and `t1`. `keepout` adds polygons of `(t, volts)`. Returns a JSON dict (`name`, `t`, `upper`, `lower` - None: no limit - `keepouts`) |
| `scopetest.mask_check(source, mask, channel="CH1", frames=1, timeout=10.0)` | does the waveform stay inside the mask? `mask` is what `make_mask` returned, its JSON text or the path of a saved file. `passed`, `frames`, `failed`, `violations` (samples outside, in all), `worst_excess` (V beyond a limit), `min_margin` (V; negative when a limit was crossed) and per frame `passed`, `violations`, `points`, `ratio`, `worst_excess`, `worst_t`, `first_t`, `margin`, `reason` |
| `scopetest.save_mask(mask, path)` · `scopetest.load_mask(path)` | write a mask to a text file (the golden waveform of a production test) and return its path / read it back as the dict `mask_check` takes |

| `scopetest.sequence(scope, steps, title="Scope test", report=None, stop_on_fail=False, frames=3, channel="CH1", operator="", notes="", restore=True, timeout=10.0)` | run a **test**: a list of steps, each of which can change things, wait, capture frames and check them, then a verdict and - with `report` - a page for the file. A step is a dict: `name`; `do` (a function or a list of functions called first: switch a supply, select a mode; an exception fails the step and goes in the report); `scope` (`{setting: value}` as for `sweep`); `settle` (s; default 0.3 when it changed anything); `frames`, `channel`; `limits` (as for `check`) and / or `mask` (as for `mask_check`); `kinds` (measurements to give statistics of); `plot` (draw the last frame in the report). A step passes when it raised nothing and every limit and the mask held; with `stop_on_fail` the steps after a failed one are not run. The scope is run if it was stopped and, with `restore`, its settings and run state are put back at the end, however it ends. Steps are checked before anything runs. `report` is an HTML path (a `.json` path gets the result as JSON): the verdict, every step with its limits, mask and statistics, and an SVG of each waveform with its mask band - one file, nothing to install to read it. Returns `title`, `passed`, `started`, `duration`, `scope`, `operator`, `notes`, `version`, `report` and per step `name`, `passed`, `failed` (labels), `error`, `skipped`, `duration`, `settings`, `frames`, `check`, `mask`, `stats`, `plot`, `band` |
| `scopetest.write_report(result, path)` | write the report of a `sequence` result again (HTML, or JSON for a `.json` path); returns the full path |

```python
import ampersift as ap

scope = ap.scope("DPO4034")
scope.run()
r = ap.scopetest.check(scope, {"freq": (990, 1010), "pk2pk": (3.0, 3.6), ("CH2", "rms"): (None, 0.05)}, frames=5)
ap.log("PASS" if r["passed"] else "FAIL", r["failed"])
for row in r["results"]:
    ap.log(f"{row['label']:<18}{row['value']:12.6g} {row['unit']:<3} margin {row['margin']:+.4g}  {row['fails']} of {r['frames']} frames out")

for row in ap.scopetest.sweep(scope, "range", [0.5, 1, 2, 5], channel="CH1", kinds=["pk2pk", "rms"], limits={"pk2pk": (3.0, 3.6)}):    # is the reading right at every range?
    ap.log(row["value"], "V range:", f"{row['measurements']['pk2pk']['mean']:.4g} V pk-pk", "ok" if row["passed"] else "OUT: " + ", ".join(row["failed"]))

ap.scopetest.log(scope, "freq_drift.csv", ["freq", "pk2pk"], interval=10, duration=3600, limits={"freq": (990, 1010)})              # an hour of drift, one line every 10 s

# a whole test with a report for the file: change things, capture, check against limits and the golden waveform
psu = ap.psu("Bench PSU")
golden = ap.scopetest.load_mask("golden_unit.json")
result = ap.scopetest.sequence(scope, [
    {"name": "3.3 V rail", "do": lambda: (psu.set_voltage(3.3), psu.output(True)), "limits": {"pk2pk": (3.0, 3.6), "freq": (990, 1010)}, "kinds": ["rms"]},
    {"name": "waveform", "mask": golden, "frames": 5},
    {"name": "at 1.8 V", "do": lambda: psu.set_voltage(1.8), "scope": {"range": 5}, "limits": {"pk2pk": (1.6, 2.0)}},
], title="Board rev B", operator="S. Ghorbani", report="reports/board_rev_b.html", stop_on_fail=True)
ap.log("PASS" if result["passed"] else "FAIL", [s["name"] for s in result["steps"] if s["passed"] is not True])

# a golden waveform: capture a good unit once, keep 50 mV and 20 us of tolerance (and 4 sigma of its own noise), check every unit against it
ap.scopetest.save_mask(ap.scopetest.make_mask(scope, "CH1", frames=20, tolerance=0.05, time_tolerance=20e-6, sigma=4), "golden_unit.json")
verdict = ap.scopetest.mask_check(scope, "golden_unit.json", frames=5)
ap.log("PASS" if verdict["passed"] else f"FAIL: {verdict['failed']} of {verdict['frames']} frames, worst {verdict['worst_excess'] * 1e3:.0f} mV outside")
```

### Eye diagrams

An eye diagram folds a digital signal on its bit time: the waveforms of many frames are laid over each other, one to three unit intervals wide,
and how open the "eye" stays says how clean the signal is. Two unit intervals - the default - are drawn as a scope draws them: half an eye, a whole eye and half an
eye, the crossings at 0.5 and 1.5 and the middle of the eye at 1 (three unit intervals: half, two whole eyes, half; one: a single eye with the crossings at its edges).
Every sample is drawn in every unit interval of the display - the windows slide by one unit interval, as on a scope - so a signal that alternates, a **square wave**, shows
both of its phases, high-low-high and low-high-low, crossing in an X at 0.5 and 1.5 like the eye of data (its bit time is half its period). To fold a square wave on its whole
*period* instead - rising edge, high, falling edge, low - give `bit_rate` as its own frequency (1000 for 1 kHz): `metrics()["clock"]` is then 1, `bit_rate` the frequency in hertz,
`ui_s` the period and `eye_width_ui` at most 0.5; an eye mask is for bit eyes and refuses a clock folded that way. `ap.eye(frames, ...)` makes one from oscilloscope frames - the same analysis as the
*Eye Diagram* card (*Add panel ▸ Instruments and control*) - and `scope.eye(n)` captures the frames first. The clock is recovered from the edges
of every frame: leave `bit_rate` out and it is found, give one a few percent off (or have a drifting transmitter) and the eye is still still.
It wants a two-level (NRZ) signal and a frame that holds a good number of bits - at least four edges, twenty or more bits is better - so choose
the timebase to show many bit times; peak-detect frames hold (min, max) pairs and cannot be folded.

| Call | |
|---|---|
| `ap.eye(frames, channel="CH1", bit_rate=None, ui=2, x_bins=240, y_bins=180, voltage_range=None, persistence=0)` | the `Eye` of `frames` (a list from `scope.capture(n)`, or one frame): `bit_rate` in bits per second (None: found), `ui` 1, 2 or 3 unit intervals drawn, the size of the density, `voltage_range=(low, high)` to fix the voltage axis, `persistence` the frames kept (0: all) |
| `eye.metrics()` | `clock`, `bit_rate`, `ui_s`, `low_v`, `high_v`, `amplitude_v`, `eye_height_v`, `eye_width_ui` / `eye_width_s`, `jitter_rms_ui` / `jitter_pp_ui` / `jitter_rms_s` / `jitter_pp_s` (the edges against the recovered clock), `snr`, `crossing_pct` (50: a symmetric eye), `lock` (0 .. 1: how well the edges agree with the clock) and `frames` |
| `eye.density(gamma=None)`, `eye.x_axis()`, `eye.y_axis()` | the colour image as a 2-D array (rows the volts of `y_axis()`, lowest first; columns the unit intervals of `x_axis()`); `gamma` scales it to 0 .. 1 (0.5 shows the faint tails) |
| `eye.add(frame)`, `eye.clear()` | fold another frame in (False and `last_error` when it cannot make an eye); start again |
| `eye.frames`, `eye.skipped`, `eye.last_error`, `eye.bit_rate`, `eye.unit_interval`, `eye.span`, `eye.channel` | what it holds |
| `eye.to_csv(path)` | the density as a CSV file (first row the phases, first column the volts); returns the full path written |
| `eye.mask_test(mask="hexagon", allowed=0.0, scale=1.0, **shape)` | the eye mask test (below): a dict with `mask`, `passed`, `hit_ratio`, `hit_bins`, `margin_pct`, `samples` |
| `workspace.eye(scope, channel="CH1", bit_rate=None, tab=None, title="Eye Diagram", ui=2, persistence=200, intensity="sqrt", mask="", mask_scale=1.0)` | the live card of a scope in a tab, found again - and given these options - at the next run (like `workspace.panel`); `mask` (`"hexagon"`, `"diamond"`, `"rectangle"`) draws a mask on the eye and shows pass / fail and the margin |
| `workspace.eye_metrics(card)` | what the card measures now - the card itself writes no numbers under the plot, this is where to read them (the same keys as `eye.metrics()`, and with a mask `mask_pass` 1 or 0, `mask_hit_ratio`, `mask_margin_pct`; empty before its first frame) |

**Eye mask test.** A mask is a region the eye must keep out of, in the coordinates of one unit interval: `u` from 0 to 1 across the bit (0.5 is the
middle of the eye, the crossings are at 0 and 1) and `level` from 0 at the low rail to 1 at the high rail, so it does not depend on the volts of the
signal. `eye.mask_test("hexagon")` counts the share of the folded samples that fall inside the mask (the `hit_ratio`) and passes when it is not above
`allowed` (0: not one sample). `margin_pct` is the usual *mask margin*: how many percent the polygons could grow, about the middle of the eye, before
the eye touches them (negative: how much they must shrink; -100 when the `top` / `bottom` limits - overshoot and undershoot - are hit whatever the
polygons are). The presets take their sizes as keywords - `"hexagon"` (`x1=0.30`, `x2=0.15`, `height=0.60`), `"diamond"` (`width=0.60`, `height=0.60`),
`"rectangle"` (`width=0.50`, `height=0.60`), each with `top=1.30` and `bottom=-0.30` (None drops a limit) - or give polygons of your own: a list of
`[(u, level), ...]` or `{"polygons": [...], "top": 1.2, "bottom": -0.2}`; `scale` resizes either. The mask repeats in every eye of the display.
The *Mask* menu of the card does the same live (the mask is drawn green while the eye keeps out of it, red when it does not, and the readout gives the
verdict and the margin).

```python
eye = scope.eye(n=20, channel="CH1")
r = eye.mask_test("hexagon", x1=0.35)                    # a wider hexagon than the default
ap.log("PASS" if r["passed"] else "FAIL", f"margin {r['margin_pct']:+.0f} %", f"{r['hit_ratio'] * 100:.3g} % of the samples inside")
eye.mask_test([[(0.3, 0.3), (0.7, 0.3), (0.7, 0.7), (0.3, 0.7)]], allowed=1e-4)                     # your own polygon; 0.01 % of the samples may enter it
```

```python
import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True, reuse=True)
scope.run()
eye = scope.eye(n=15, channel="CH1")                    # 15 frames are captured; the bit rate is found from the edges
m = eye.metrics()
ap.log(f"{m['bit_rate']:.0f} bit/s, eye height {m['eye_height_v']:.2f} V, width {m['eye_width_ui']:.2f} UI, jitter {m['jitter_rms_s'] * 1e6:.1f} us rms")
eye.to_csv("eye.csv")                                   # the density, for a spreadsheet or a plot of your own
scope.stop()
```

## LuxProbe (`ap.luxprobe`, `ap.vision`)

A **LuxProbe** reads displays, lamps, dials, counters and clocks from a camera and publishes what it reads as *properties* (see [LUXPROBE.md](LUXPROBE.md)
for what it reads, the decoders and the profile). `ap.luxprobe(name=None)` returns the one called `name` (or the only one) as a `LuxProbe`; `ap.add_device("luxprobe", ...)`
adds one (`backend="qt"` / `"opencv"` / `"file"`, `camera=`, `width=`, `height=`, `fps=`, `lock_exposure=`, `exposure=`, `stall_timeout_s=`; `simulated=True` photographs a virtual panel).
The numeric properties are also channels of the device: `lp.channels()`, `lp.channel("display")`, `ap.export.csv(lp, ...)`, every widget card.

| | |
|---|---|
| `status()` | `connected`, `fps` (pictures a second from the camera), `process_fps`, `latency_ms` (analysis time of a picture), `frames` / `analysed` / `dropped`, `frame` (picture size), `plane`, `source`, `error`, `properties`, `rois`; never connects |
| `properties()` | `{name: {"value", "text", "unit", "type", "choices", "confidence", "valid", "t", "age", "message", "roi", "output"}}`; a region's primary reading is named after it, other outputs `region.output` (`"fault_led.color"`); `value` stays at the last good reading, `age` (s) says how old it is; empty while nothing has been read; never connects |
| `value(name)` | the newest good value (a number, a text, `"on"` / `"off"` / `"blink"` ...); connects first |
| `wait_for(name, value=None, timeout=10.0)` | wait until the property has a usable reading and, with `value`, equals it (a number, a text, or a function of the value); returns its dict; `TimeoutError`; connects first |
| `wait_change(name, timeout=10.0)` | wait until the reading differs from what it is now; returns its dict; connects first |
| `frame()` | the newest camera picture as a `uint8` array `(h, w, 3)` (RGB); connects first, waits a few seconds for the first picture |
| `snapshot(path=None, overlay=False)` | the picture as an array, or saved as a PNG (returns the path); `overlay` draws the regions and values over it as RUN mode does (60 % opaque); connects first |
| `profile()` | the profile as a dict: `quad`, `plane`, `process_hz`, `rois`; never connects |
| `regions()` | the names of the regions; never connects |
| `set_profile(profile)` | use a whole profile: a dict, a `ProbeConfig` or the path of a `.luxprobe.json` file; saved with the source, used at once by a running probe; a profile that cannot be used raises `DeviceError` naming the region and the setting; returns it as stored; never connects |
| `save_profile(path)`, `load_profile(path)` | write / read a `.luxprobe.json` file; never connect |
| `set_corners(corners=None, plane=None)` | the plane's four corners as `(x, y)` shares of the picture (top-left, top-right, bottom-right, bottom-left; `None`: the whole picture) and the size `(w, h)` in pixels the plane is straightened to (the real proportions of the front panel); never connects |
| `add_region(name, rect, decoder="seven_segment", params=None, **settings)` | add a region: `rect` is `[x, y, w, h]` in 0..1 of the plane, `params` the decoder's settings, `settings` the region's own (`unit=`, `scale=`, `offset=`, `polarity=`, `threshold=`, `accumulate=`, `window_s=`, `smoothing=`, `on_change=`); returns the region as stored; never connects |
| `set_region(name, rect=None, params=None, **settings)` | change a region (`params` are merged into the old ones); returns it; never connects |
| `remove_region(name)` | delete a region; never connects |
| `teach(region, **hint)` | teach a decoder from what the camera sees now: `text="12.34"` (an LCD), `text="012345"` (a counter's wheels at rest), `state="on"` / `"off"` with `color="green"` (a lamp), `point="min"` / `"max"` or `point="mark", value=5.0` (a dial); the lesson is stored in the profile; connects first |
| `controls()`, `set_controls(**values)` | the camera settings the source can change (none for most) and a change of them; connect first |

```python
import ampersift as ap

lp = ap.add_device("luxprobe", simulated=True, connect=True, reuse=True)
lp.wait_for("power_led", "on")
volts = lp.value("display")                                    # 12.28
lp.add_region("spare", [0.05, 0.75, 0.2, 0.15], "seven_segment", {"digits": 3}, unit="A")
print(lp.properties()["fault_led.blink_hz"]["value"], lp.channel("display").latest())
lp.snapshot("panel.png", overlay=True)
```

`ap.vision` works without a device:

| | |
|---|---|
| `vision.decoders()` | the decoders: `[{"kind", "label", "description", "params", "outputs", "teaches", "available", "teach_actions"}]`; `params` lists every setting with its `name`, `type`, `default`, `min` / `max` / `choices` and `help` |
| `vision.cameras()` | the cameras that can be used, `[{"kind", "id", "name"}]` - listed, never opened |
| `vision.demo_profile()` | the profile of the simulated panel (a starting point for your own) |
| `vision.plugins(folder=None)` | load decoders you wrote (`~/.ampersift/luxprobe/*.py` and the entry point group `ampersift.luxprobe.decoders`); returns what was loaded, a file that fails is listed with its error |
| `vision.analyse(picture, profile)` | read the regions of a profile from one picture (an array `(h, w, 3)` or the path of a picture file; the profile a dict or the path of a `.luxprobe.json`): `{"properties", "rois", "frame", "plane", "ms", "error"}`. One picture has no past: a lamp's blinking and the holding of a scanned display need a running probe |
| `vision.model_info(path=None)` | the neural models of the `neural_digits` / `neural_dials` decoders (`"builtin"` is the digit network that comes with LuxProbe): without `path` which kinds of model file can be run here, `{"onnx": {"available", "why"}, "tflite": {...}}` (`why` says what to install); with the path of a `.onnx` / `.tflite` file what it asks for and gives, `{"path", "format", "layout", "height", "width", "channels", "dtype", "outputs", "type"}` (`type`: `class11`, `class100`, `digit_cont`, `analog_cont`, empty when the number of outputs fits none) |

## Channels

A channel is one stream of readings: a PPK2 / Arc's current (`I`, A), a bench instrument's channel (a multimeter's reading, a supply's
`V`, `I`, `P`, `Vset`, an attenuator channel, a chamber's `T` and `Tset`), a field found in UART lines or a number a script publishes
([signals](#your-own-numbers-signals)). They are the numbers the widget cards show ([WIDGETS.md](WIDGETS.md)).

| Call | |
|---|---|
| `ap.channels(kind=None, source=None, session=None)` | the channels now, live session first; narrow by `kind` (`"power"`, `"instrument"`, `"field"`, `"signal"`), `source` (a device) or `session` (`"live"` or a recording's id) |
| `ap.channel(source, name=None)` | one channel: by label or key (`ap.channel("Bench PSU · V")`) or by source and name (`ap.channel("Bench PSU", "V")`) |
| `ap.read(source, name=None)` | its newest value |

A `Channel` has `key`, `label`, `name`, `unit`, `source`, `source_name`, `session`, `kind`, `alive()`, `latest()` (None before the first
reading), `age()`, `window(seconds, max_points=1200)` → `(t, value)` arrays, `values(seconds, max_points=20000)`, `stats(seconds)`
(`n`, `last`, `min`, `max`, `mean`, `std`, `rms`, `median`, `pkpk`, `rate`), `stats_between(t0, t1)` (the same for a stretch of the recent
past: times relative to now, so `stats_between(-6, -2)` is the four seconds that ended two seconds ago) and `wait(condition=None, timeout=10.0)` (the next reading, or the
first for which `condition(value)` is true).

### Your own numbers: signals

The cards show *channels*, so a number the script computes - the peak-to-peak of a captured frame, the charge drawn so far, a battery
level - has to become one to be shown on a gauge, a readout, a level bar or a plot. `ap.signal(name, unit)` makes such a channel (a
**signal**): it appears in the channel menu of every card under *Script*, in `ap.channels(kind="signal")`, and `Signal.key` is what a card's
`keys=[...]` takes.

| Call | |
|---|---|
| `ap.signal(name, unit="", color="")` | make (or find) the signal `name` and return its `Signal`; the unit is shown by the cards (`"V"`, `"Hz"`); the unit `"%"` gives the gauges a fixed 0 .. 100 scale; `color` is `"#rrggbb"` |
| `ap.signals()` | the signals there are, in the order they were made |
| `signal.set(value, t=None)` | publish a reading: now, or at `t` seconds on the session timeline (readings stay in time order); NaN is an overload |
| `signal.extend(values, t)` | several readings at once, at the session times `t` (seconds, in order) |
| `signal.latest()`, `signal.channel` | the newest reading (None before the first); the `Channel` handle (`window()`, `stats()`, `wait()` ...) |
| `signal.name`, `signal.unit`, `signal.color`, `signal.label`, `signal.key` | what the cards show (`"Script · <name>"`) and the key they take |
| `signal.clear()`, `signal.remove()` | forget the readings; delete the channel (a card that shows it no longer finds it) |

A signal lives while the application runs, so a card can keep showing it after the script ends; it is shown live and not recorded (export
what you need, `ap.export.*`). A card is given a signal from the script like any other channel:

```python
import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.run()
swing = ap.signal("CH1 peak to peak", unit="V")
tab = ap.workspace.new_tab("Scope gauges", "empty")
ap.workspace.add_panel("w_gauge", tab=tab, title="CH1 amplitude", keys=[swing.key], window_s=30)
for _ in range(12):
    swing.set(scope.measure("CH1", ["pk2pk"], frame=scope.wait_frame(timeout=5))["pk2pk"])
    ap.sleep(0.3)
scope.stop()
```

## Events

Markers, annotations, UART pattern hits, logic edges and device events (every step of a sweep, `Output on`, `Run`) are events on the
session timeline.

| Call | |
|---|---|
| `ap.events(kinds=None, since=None, until=None, source=None, session="live", limit=100000)` | `EventInfo` list (`id`, `t`, `kind`, `label`, `source`, `end`, `color`, `data`), oldest first; `kinds` is `"marker"`, `"annotation"`, `"pattern"`, `"edge"`, `"external"` or a list |
| `ap.marker(label="Marker", t=None, source=None, color="#ffd23f")` | put a marker on the charts (default now) |
| `ap.annotate(text, t=None, source=None, color="#ffd23f", y=None)` | a text note on the charts; `y` is the current in A it sits at |
| `ap.remove_event(event)` | delete one |
| `ap.wait_event(label=None, kinds=None, regex=False, timeout=10.0, since=None)` | wait for an event from now on whose label contains `label`; `TimeoutError` |

Markers and annotations are saved in a recording.

### UART event rules (`ap.rules`)

`rules.all()`, `rules.add(name, pattern, regex=False, case=False, source=None, color="#ffd23f", enabled=True)`, `rules.remove(rule)`,
`rules.set_enabled(rule, enabled)`, `rules.clear()`: the rules of *Tools ▸ UART event rules*. A matching line becomes a `pattern` event.

```python
ap.rules.add("brown-out", r"BOR|brown.?out", regex=True)
ev = ap.wait_event("brown-out", kinds="pattern", timeout=60)
ap.annotate("device reset here", t=ev.t)
```

### Capture on event (`ap.captures`)

*Tools ▸ Capture on event* holds rules of the form **when this happens, capture the oscilloscope**: a channel - a PPK2's current, a multimeter reading,
a UART field, a number a script publishes (`ap.signal`) - leaves the window `below` .. `above`, or an event arrives on the timeline (a UART line that
matched a `rules` pattern, a marker ...), or a frame of the scope itself carries a message the scope's decoder reads (a UART text, an I2C transaction; the
frame that held it is the first one captured). The application then takes `frames` frames of a scope, writes each as a CSV file (the format of `export.frame`)
and puts a marker on the timeline at the moment it saw the event; the marker's `data` carries the file names. The rules are saved with the settings and
work with no script running; a PPK2's current is watched through its min / max envelope, so a spike shorter than a poll (about 50 ms) is still seen. A
rule fires once per excursion - the value has to come back inside the window before it can fire again - and holds off for `holdoff` seconds after a
capture; `max_fires` stops it for good. The capture starts when the application *sees* the event, so it shows what follows it: for the signal
before it use the scope's own trigger (`arm="single"`) or a recording. A rule never connects a scope by itself: an unconnected scope is an `error` in
the history.

| Call | |
|---|---|
| `captures.add(name, when="channel", channel=None, above=None, below=None, hold=0.0, event="", regex=False, kinds=("pattern",), scope=None, arm="next", frames=1, folder=None, marker=True, holdoff=5.0, max_fires=0, enabled=True, protocol="uart", channel2=None, baud=0.0, bits=8, parity="N", stop=1.0, idle_high=True, msb_first=False)` | add a rule, returns it as a dict; a rule of the same `name` is replaced, so a script can run again and again. `channel` is a `Channel`, a `Signal`, its label (`"PPK A · I"`) or key; `above` / `below` are in the channel's unit (amperes for a current) and `hold` is how many seconds it must stay out; `kinds` are names of `events` (`"pattern"`, `"marker"`, `"annotation"`, `"edge"`, `"external"`); `arm` is `"next"` (the next frames the scope delivers; a stopped scope is started and stopped again), `"single"` (a single trigger, waits for the scope's own trigger) or `"force"`; `folder` defaults to `captures` in the recordings folder. `when="decode"` reads the scope's own frames: `protocol="uart"` decodes the characters on the scope channel `channel` (`"CH1"`) at `baud` (`bits`, `parity` N / E / O / M / S, `stop`, `idle_high=False` for RS-232 levels, `msb_first`; a byte with a parity or framing error reads `?`), `protocol="i2c"` an I2C transaction with `channel` as SCL and `channel2` as SDA, which reads like `START ADDR 0x50 W ACK DATA 0x12 ACK STOP` (`NACK` when not acknowledged); the rule fires when the message contains `event` (a regex with `regex`; empty: any message), and the frame that held it is the first of the `frames` captured - `frames=1` saves it without touching the scope. The scope needs at least 4 samples per bit |
| `captures.all()` | the rules as dicts (the arguments of `add`, with `hold_s` and `holdoff_s`, plus `id` and `fires`) |
| `captures.remove(rule)` · `captures.clear()` | delete a rule (its name, id or the dict) / every rule; `remove` returns False when there is none |
| `captures.set_enabled(rule, enabled)` | switch a rule off or on (on: it looks at what happens from then on); False when there is none |
| `captures.reset(rule=None)` | forget the counters and the holdoff of a rule (all when None): one that reached `max_fires` can fire again |
| `captures.fire(rule, t=None, cause="")` | perform a rule's capture now, in this script, as if it had seen its event at `t` (s on the timeline, default now); returns its history entry; the rule's counters are not touched |
| `captures.history(limit=50)` | the last captures, oldest first: `n`, `rule`, `name`, `cause`, `t`, `wall`, `state` (`capturing`, `done`, `error`, `skipped`), `scope`, `frames`, `files`, `marker` (the event's id) and `error` |
| `captures.wait(rule=None, timeout=30.0)` | wait for the next capture to finish (one already running counts), of `rule` or any; returns its history entry; `TimeoutError` |

```python
import ampersift as ap

scope = ap.scope("DPO4034")
scope.trigger(source="CH1", edge="rise", level=1.5)
ap.captures.add("current spike", channel="PPK A · I", above=50e-3, hold=0.002, scope=scope, frames=2, folder="spikes")
ap.captures.add("watchdog", when="event", event="WATCHDOG", kinds="pattern", scope=scope, arm="single")
ap.captures.add("eeprom nack", when="decode", protocol="i2c", channel="CH1", channel2="CH2", event="NACK", scope=scope, frames=1)       # the frame with the failed transfer
while not ap.stopped():
    done = ap.captures.wait(timeout=None)                       # until Stop
    ap.log(done["name"], done["state"], done["files"] or done["error"])
```

## Sweep (`ap.sweep`)

The Sweep card's engine: step, ramp and repeat a supply's voltage or current limit, an attenuator channel, a chamber's temperature or a PPK2 /
Arc voltage ([SWEEP.md](SWEEP.md)). Targets have keys `"<source id>|<param>"` (`voltage`, `current`, `att:<n>`, `att:all`, `temperature`).

| Call | |
|---|---|
| `sweep.targets()` | what can be swept: `Target` (`key`, `source`, `source_name`, `param`, `label`, `unit`, `lo`, `hi`, `note` - why it cannot be swept now) |
| `sweep.target(source, param=None)` | one target by key, or a device and a `param` (the device's first quantity by default) |
| `sweep.program(steps, repeat=1, end="keep", settle=None, settle_timeout=None)` | a program from `(value, seconds)` / `(value, seconds, "ramp")` steps; `end` is `"keep"`, `"initial"` or `"off"`; `repeat=0` repeats until stopped |
| `sweep.parse(text, target)` | the card's text syntax: `"2V 200min, ramp 3V 30s, repeat 3, then off"` |
| `sweep.run(target, program, wait=True, time_scale=1.0, mark=True, detach=False, timeout=None)` | run a program (a `Program`, text or a list of steps) on its own thread |

`sweep.run` refuses, with the reason, a device that is not connected, a PPK2 in ampere mode, a value outside the device's range and an
end action it cannot do; it does not ask for confirmation (the script is the confirmation). With `wait=True` it returns when the
program has ended - raising `DeviceError` if it failed - otherwise at once. It returns a `SweepRun`: `state` (`running`, `paused`,
`finished`, `idle`, `error`), `error`, `done`, `value`, `target`, `progress()` (`elapsed_s`, `total_s`, `remaining_s`, `segment`, `cycle`,
`value`, `actual`, `settling`), `pause()`, `resume()`, `stop()`, `wait(timeout=None, raise_on_error=True)`.

```python
psu = ap.psu("Bench PSU")
run = ap.sweep.run(psu, "3.3V 10s, ramp 1.8V 20s, 1.8V 10s, then return", wait=False)
while not run.done:
    ap.log(f"{run.progress()['elapsed_s']:.0f} s  {psu.voltage():.3f} V")
    ap.sleep(5)
run.wait()
ap.sweep.run(ap.sweep.target(att, "att:all"), [(0, 10), (30, 10, "ramp")])    # an attenuator, in dB
```

## Recording (`ap.recording`)

`recording.start(name="session")` starts recording every source (sources connected later join) and returns the folder;
`recording.pause()`, `recording.resume()`, `recording.stop()` (returns the folder), `recording.state()` (`idle`, `recording`, `paused`,
`stopped`, `error`), `recording.active()`, `recording.path()`, `recording.stats()`, `recording.folder()` (the recordings directory),
`recording.list_recordings()`, `recording.open(path, show=False)` (a relative `path` is taken from the script's folder; a saved recording as a session next to the live one: its channels are
`ap.channels(session=rec.id)`, its events `ap.events(session=rec.id)`; `show=True` also opens its analysis tab) and `recording.close(rec)`.
The format is in [RECORDING_FORMAT.md](RECORDING_FORMAT.md).

## Export (`ap.export`)

A window is the last `seconds`, or `t0`..`t1` on the session timeline; by default all retained data. Every `path` follows the path rules
of the [Conventions](#conventions): `"frames/run1.csv"` is written next to a saved script (else under `<config dir>/scripts`) with the folder
`frames` made, `"~/data/run1.csv"` in the home folder, an absolute path where it says - and `ap.recording.folder() / "run1.csv"` is a path
too. A path that cannot be written raises `ScriptError` naming it and the reason (`cannot write C:\...\run1.csv: Permission denied`). The
functions return the rows written; `export.analysis` the path.

| Call | |
|---|---|
| `export.csv(source, path, seconds=None, t0=None, t1=None, mode="raw", session="live")` | a source's data: a PPK2 / Arc's samples (`mode="raw"` or `"envelope"`), an instrument's readings, a UART's lines, a scope's newest frame; returns the rows |
| `export.log(path, source=None, seconds=None, t0=None, t1=None, session="live")` | UART lines of all UARTs or one |
| `export.frame(source, path)` | a `ScopeFrame`, or a scope's newest frame, as CSV |
| `export.analysis(path, **sections)` | one JSON document from named values (numbers, lists, dicts, numpy values) |
| `export.window_recording(t0, t1, name="", session="live")` | a window saved as a new recording |
| `export.events_csv(path, session="live")` | markers and annotations |

## Power analysis (`ap.power`)

Where does a device's current go? `power.states` finds the distinct currents of a PPK2 / Otii Arc window - sleep, listen, transmit ... - as the modes
of the histogram of the current on a logarithmic axis (levels at least `min_ratio` = 1.25 times apart, at most `max_states`), cuts the window into
stays in them (a blip shorter than `min_duration` = 0.5 ms is absorbed by its neighbours) and says, per state, how long the device stays there, how
often, and what share of the charge and energy it costs. The figures of each stay are the exact statistics of its samples; which samples belong to
which state is an estimate, as for the sleep / active split (`PowerSource.activity`, which stays as the two-state view). It is the *Power States* card
(*Add panel ▸ Power and analysis*) for scripts. Currents are in A, charges in C, energies in J, times in s, as in `PowerSource.stats`.

| Call | |
|---|---|
| `power.states(source, seconds=None, t0=None, t1=None, session="live", max_states=6, min_ratio=1.25, min_duration=0.0005, thresholds=None, voltage=None, names=None, periods=True)` | the analysis of a window of a PPK2 / Arc (a device, its name or id, or its `Channel`; `session` is `"live"` or an opened recording): the last `seconds`, or `t0` .. `t1`, by default all retained. `thresholds=[1e-3, 10e-3]` gives the boundaries (A) instead of finding them; `voltage` (V) makes the energies (default: the supply the source is known to give, else None); `names` label the states, lowest current first. A dict: `states` (lowest first: `name`, `mean` / `min` / `max` / `std`, `low` / `high` boundaries, `time`, `time_share`, `charge`, `charge_share`, `energy`, `energy_share`, `visits`, `dwell_mean` / `dwell_min` / `dwell_max`), `transitions` (`[i][j]`: changes from state i to j), `thresholds`, `duration`, `mean`, `charge`, `energy`, `voltage`, `note` and `periods` (`state`, `t`, `end`, `mean`, `charge`, `duration`; `periods=False` leaves them out); None without samples |
| `power.battery_life(current, capacity_mah, usable=1.0, self_discharge=0.0)` | `hours`, `days`, `years` a battery lasts at an average `current` (A, or a dict with `mean` such as `states` and `PowerSource.stats` return); `usable` is the share of the capacity that can be drawn, `self_discharge` the percent per year (an extra constant current) |
| `power.what_if(analysis, time=None, current=None, fixed_cycle=True, capacity_mah=None, usable=1.0, self_discharge=0.0)` | what the average current (and the life) would become if states changed: `time={"S2 (highest)": 0.5}` halves the time spent in a state, `current={"sleep": 0.8}` cuts its current by 20 %; states are named by `name` or counted from 0. With `fixed_cycle` the time one state gains or loses goes to or comes from the lowest state (it then takes no factor of its own); without it the cycle gets longer or shorter. `mean_before` / `mean_after`, `change_pct`, `time_shares`, and with `capacity_mah` `life_before_days`, `life_after_days`, `life_change_pct` |
| `power.compare(a, b, tolerance=1.5, capacity_mah=None, usable=1.0, self_discharge=0.0)` | two `states` analyses state by state (A the reference): `rows` pair states whose currents are within `tolerance` (an unmatched one is listed alone; raise it, say to 20, when a state's current changed a lot) with the change of current, of time share and of the state's `contribution` to the average; `a_mean`, `b_mean`, `mean_change_pct`, `a_power` / `b_power` with a supply voltage, `a_life_days` / `b_life_days` / `life_change_pct` with `capacity_mah`, and `headline`, the result in a sentence |

| `power.event_energy(source, events=None, label=None, kinds="pattern", regex=False, pre=0.0, post=0.05, until_next=False, baseline=None, seconds=None, t0=None, t1=None, session="live", voltage=None, limit=20000)` | what each occurrence of an event costs. The events are `events` (a list of `EventInfo`, of times in s, or of `(time, label)`) or, by default, those of `kinds` whose label contains `label` (a regex with `regex`) in the window, as for `states`. Each event's window runs `pre` s before to `post` s after it - a line printed when a transmission ends wants `pre`, one printed when it starts wants `post` - or, with `until_next`, to the next event. `baseline` (A, `"auto"` = the sleep floor of the window, or None) is taken away for the `net_*` figures. `events`: per event `t`, `label`, `source`, `start`, `end`, `duration`, `mean`, `peak`, `charge`, `energy`, `net_charge`, `net_energy`; `summary`: `n` and for `charge`, `net_charge`, `energy`, `net_energy`, `duration` the `mean`, `std`, `min`, `max`, `total`; also `baseline`, `voltage` |

| `power.cycle(source, seconds=None, t0=None, t1=None, session="live", events=None, label=None, kinds="pattern", regex=False, merge=0.05, pre=0.0, bins=200, voltage=None, max_states=6, min_ratio=1.25, min_duration=0.0005)` | the duty cycle of a device that wakes up again and again: how often, how steady, and what one average cycle looks like and costs. The wake-ups are the times of `events` / of the events of `kinds` whose `label` matches, or - by default - each run of stays above the lowest power state in the window (runs closer than `merge` s joined). A cycle runs from `pre` s before a wake-up to `pre` s before the next. Returns `period` (median, s), `interval` (`n`, `period`, `mean`, `std`, `min`, `max`, `jitter_pp`, `drift_ppm` = the straight-line change of the interval per cycle), `cycles` (per cycle `t`, `interval`, `duration`, `active`, `charge`, `mean`, `peak`, `energy`), `n`, the spread (`mean`, `std`, `min`, `max`) of `charge`, `mean`, `peak`, `active` and `energy` over the cycles, `average_current`, `duty` and `profile`: the average cycle on `bins` points (`t` from the wake-up; `mean`, `low`, `high`, `std` across the cycles, A). Fewer than 3 wake-ups: `n` 0, `profile` None, `note` says why; None without samples |

| `power.battery_models()` | the models of the Battery Simulation tab (built-in and your own) as dicts: `id`, `name`, `manufacturer`, `chemistry`, `capacity_mah`, `v_nominal`, `cutoff_v`, `temps`, `currents_ma`, `builtin`, `usable`, `problems` |
| `power.battery_runtime(load, model, temp=23.0, peak=None, soc=1.0, dut_min_v=0.0, mode="current", power=None)` | how long such a battery lasts under a load - from its discharge curves at that current and temperature, the voltage drop under peaks and the cut-off voltage, not just capacity over current. `load` is a current (A) or what `states` / `cycle` returned (their mean, highest peak, and for a cycle how much the cycles differ); `model` is an `id` or `name`; `temp` in degC (a list gives a list); `soc` the charge to start from; `dut_min_v` the lowest voltage the device runs on; `mode="power"` a load of constant power (`power` W, default mean current x nominal voltage). `seconds`, `hours`, `days`, `years` (None for a load too small to estimate), `low_days` .. `high_days` (one sigma), `sigma`, `confidence`, `reasons`, `basis`, `mean`, `peak`, `temp`, `soc`, `model`, `model_id`, `capacity_mah` |

```python
import ampersift as ap

ppk = ap.ppk2("PPK A")
now = ap.power.states(ppk, seconds=30, voltage=3.3, names=["sleep", "rx", "tx"])
for s in now["states"]:
    ap.log(f"{s['name']:<6} {s['mean'] * 1e3:8.3f} mA  {s['time_share'] * 100:5.1f} % of the time  {s['energy_share'] * 100:5.1f} % of the energy  "
           f"{s['visits']} visits of {s['dwell_mean'] * 1e3:.1f} ms")
life = ap.power.battery_life(now, capacity_mah=220, usable=0.85)             # a CR2032
ap.log(f"average {now['mean'] * 1e6:.1f} uA: {life['days']:.0f} days")
better = ap.power.what_if(now, time={"tx": 0.5}, capacity_mah=220, usable=0.85)     # transmit half as long, sleep the rest
ap.log(f"halving the transmit time: {better['change_pct']:+.1f} % current, battery life {better['life_change_pct']:+.1f} %")

# the same average on a real battery model: curves, temperature and the drop under the transmit peaks
for t in (-10, 23, 45):
    r = ap.power.battery_runtime(now, "hcb-cp502440", temp=t)
    ap.log(f"{t:>4} degC: {r['days']:.0f} days ({r['low_days']:.0f} .. {r['high_days']:.0f}), {r['confidence']} confidence")

# the duty cycle: how often it wakes, how steady that is, and what the average cycle looks like
c = ap.power.cycle(ppk, seconds=120, voltage=3.3)
ap.log(f"wakes every {c['period']:.3f} s (jitter {c['interval']['jitter_pp'] * 1e3:.1f} ms p-p, drift {c['interval']['drift_ppm']:+.0f} ppm), "
       f"awake {c['duty'] * 100:.2f} % of the time, {c['energy']['mean'] * 1e6:.0f} uJ per cycle +- {c['energy']['std'] * 1e6:.0f}")

# what one "TX done" line costs: the 40 ms before it, the sleep floor taken away
ap.rules.add("tx done", r"TX done")
tx = ap.power.event_energy(ppk, label="tx done", seconds=60, pre=0.04, post=0.005, baseline="auto", voltage=3.3)
ap.log(f"{tx['summary']['n']} transmissions, {tx['summary']['net_energy']['mean'] * 1e6:.1f} uJ each +- {tx['summary']['net_energy']['std'] * 1e6:.1f}")

# firmware A against firmware B: two recordings of the same test
a = ap.power.states("PPK A", session=ap.recording.open("fw_a"), voltage=3.3)
b = ap.power.states("PPK A", session=ap.recording.open("fw_b"), voltage=3.3)
ap.log(ap.power.compare(a, b, capacity_mah=220)["headline"])
```

## Test results for CI (`ap.report`)

A script that checks something records **cases** - each a pass, a fail or a skip, with a message and the time it took - and the **values** it measured. With
`--report FILE` the file is written when the run ends: **JUnit XML** for a `.xml` name (Jenkins, GitLab CI, GitHub Actions, Azure DevOps and most other CI systems
read it), JSON otherwise. The exit code is **3** when the script finished but a case did not pass (1 stays for the script breaking, 124 for `--timeout`), so a job
fails without parsing anything. `scopetest.sequence` records each of its steps as a case by itself. The record belongs to the run - the Scripts tab, `--run` and a
script sent through the control API each have their own.

| Call | |
|---|---|
| `report.case(name, passed, message="", duration=None, suite="")` | record a test case: `passed` True / False, or None for one that was not run (skipped). `message` says why it failed (it goes in the report), `duration` is its time in seconds, `suite` groups cases (the `classname` of JUnit). Returns the entry |
| `report.metric(name, value, unit="")` | record a measured value (a property of the suite in JUnit, a list in the JSON); returns the entry |
| `report.cases()` / `report.metrics()` | what was recorded so far, oldest first (`name`, `passed`, `message`, `duration`, `suite`, `t` / `name`, `value`, `unit`, `t`) |
| `report.summary()` | `tests`, `passed`, `failed`, `skipped` of the cases so far |
| `report.clear()` | forget the cases and values |
| `report.write(path, title=None)` | write the report of the moment to a file (`.xml` JUnit, else JSON) and return its path - the file `--report` writes at the end |

The JSON document has `script`, `args`, `state` (`finished`, `error`, `timeout`, `interrupted`), `exit_code`, `started`, `finished`, `duration`, `simulated`, `summary`,
`cases`, `metrics`, `failure` (`kind`, `message`, `line`, `text` of what the script died of, else None) and the `stdout` / `stderr` of the run (the last 200 kB).

```bash
python -m app --config-dir ci-config --timeout 900 --report result.xml --run production_test.py
```

```python
import ampersift as ap

ppk = ap.ppk2("PPK A")
st = ap.power.states(ppk, seconds=10, voltage=3.3)
sleep_ua = st["states"][0]["mean"] * 1e6
ap.report.metric("sleep current", sleep_ua, "uA")
ap.report.case("sleep below 5 uA", sleep_ua < 5, f"sleeps at {sleep_ua:.1f} uA")
ap.report.case("wakes every second", abs(ap.power.cycle(ppk, seconds=30)["period"] - 1.0) < 0.2, "the wake-up interval is off")
```

## Publishing (`ap.publish`)

Other systems read the application's numbers without a script of their own: `publish.prometheus()` serves them for **Prometheus** (and Grafana on top of it) to
scrape, `publish.mqtt()` sends them to an **MQTT** broker (Node-RED, Home Assistant, Mosquitto, a data logger). A publisher belongs to the application, not to the
script that started it: it keeps running when the script ends, until `publish.stop()` or the application closes. Both are also command-line options -
`--metrics [PORT]` and `--mqtt BROKER`, see the README - which work in a window, with `--serve` and with `--run`, so an unattended rig publishes from its start.

| Call | |
|---|---|
| `publish.prometheus(port=9109, bind="127.0.0.1", token=None)` | serve `GET /metrics` (Prometheus text format; `/health` answers `ok`) on `bind`:`port` (0 = any free port). `"127.0.0.1"` is this computer only; another address needs a `token` (at least 8 characters) that the scraper sends as `Authorization: Bearer ...`. Returns `{"id", "kind", "url", "bind", "requests", "errors", "token"}`; `ScriptError` when the port is taken |
| `publish.mqtt(broker, topic="ampersift", interval=1.0, username=None, password=None, tls=False, retain=False, qos=0, events=True, captures=True)` | publish to a broker (`"host"`, `"host:1883"`, `"mqtt://host"`, `"mqtts://host"` = TLS, port 8883) in the background. A broker that is down is retried with a growing pause (1 s .. 30 s), not an error. Returns `{"id", "kind", "broker", "topic", "connected", "published", "dropped", "errors", "reconnects", "last_error", "interval"}` |
| `publish.stop(id=None)` | stop the publisher with this `id`, or all of them; returns how many were stopped |
| `publish.all()` | the publishers that run, each as the dict above with its current counters |

**What Prometheus gets** - the newest value of every live channel and the state of the application:

| Metric | Labels | |
|---|---|---|
| `ampersift_up`, `ampersift_info` | `version` | 1 while the application runs |
| `ampersift_device_up` | `source`, `source_id`, `kind` | 1 when the source is connected and delivering |
| `ampersift_device_samples_total`, `ampersift_device_lines_total`, `ampersift_device_dropped_total` | the same | readings or frames, UART lines, readings lost |
| `ampersift_scope_frames_total` | `source`, `source_id` | oscilloscope frames received |
| `ampersift_channel_value` | `source`, `source_id`, `channel`, `unit`, `kind` | the newest value of a channel, in its unit (currents in A); `kind` is `power` (PPK2 / Arc current), `series` (readings of a supply, meter, chamber ...), `uart_field` (a number in UART lines) or `signal` (`ap.signal`) |
| `ampersift_channel_age_seconds` | the same | how long ago that value arrived - alert on it to notice a source that went quiet |
| `ampersift_events` | `kind` | events on the timeline, by kind |
| `ampersift_recording_active` | | 1 while a recording is being made |
| `ampersift_capture_fires_total` | `rule` | how often a capture rule fired |

```yaml
scrape_configs:
  - job_name: ampersift
    scrape_interval: 5s
    authorization: {credentials: "the-token"}        # only when the endpoint has a token
    static_configs: [{targets: ["bench-pc:9109"]}]
```

**What MQTT gets** (under `topic`; a name that goes into a topic has `/`, `+` and `#` replaced by `_`):

| Topic | Payload |
|---|---|
| `<topic>/status` | `online` once connected, `offline` when the connection ends (the last will: also when the application is killed); always retained |
| `<topic>/channel/<source>/<channel>` | JSON `{"value", "unit", "t", "age", "source", "channel", "kind"}` every `interval` s - `t` is the time of the snapshot (Unix s), `age` how old the value was |
| `<topic>/device/<source>/state` | the source's state as text: `idle`, `connecting`, `running`, `stalled`, `reconnecting`, `error` |
| `<topic>/event` (with `events`) | JSON `{"t", "kind", "label", "source", "data"}` for each event as it happens: markers, UART pattern hits, annotations (`t` in session seconds, as `ap.events()`) |
| `<topic>/capture` (with `captures`) | JSON `{"n", "name", "cause", "t", "state", "scope", "frames", "files", "error"}` once for each finished capture of a capture rule |

With `retain` the broker keeps the latest message of every topic (a dashboard that connects later sees the last values at once). `qos=1` waits for the broker to
acknowledge each message. Messages that cannot be sent while the broker is away are dropped and counted (`dropped`), never queued without limit. The password
is never printed or returned; TLS checks the broker's certificate against the system's certificate authorities (no client certificates).

```python
import ampersift as ap

ap.publish.prometheus(port=9109)                                                # http://127.0.0.1:9109/metrics
info = ap.publish.mqtt("mqtt://broker.lan", topic="lab/bench1", interval=2, retain=True, username="rig", password="...")
ap.log("publishing to", info["broker"])
# ... the script may end: both go on until ap.publish.stop() or the application closes
```

## Unattended running (`ap.unattended`)

A rig that nobody watches needs two things beyond a script: a recording that does not grow without end, and sources that come back after a failure. `unattended.record()`
rolls the recording over every so often and prunes the old ones; `unattended.reconnect()` connects a source that failed and gave up. Like the publishers they belong to the
application, not to the script that started them, and they are the options `--record` and `--reconnect` of `python -m app --serve`. The sources, UART rules and capture rules
are saved as they change, so a restart begins where the last run ended ([docs/INTEGRATION.md](INTEGRATION.md#an-unattended-rig)).

| Call | |
|---|---|
| `unattended.record(name="rig", every=24.0, keep=0)` | record every source and roll over to a new recording every `every` hours (0 = never; at least a minute otherwise); the folders are named after `name` and the time (`recording.folder()` is where). With `keep` the oldest recordings *this call made* beyond the newest `keep` are deleted once they are finished - nothing else is ever deleted, and the limit also holds after a restart (the names are kept in `.rolling-<name>.json` in the recordings folder). A recording that is already running is taken over; one that failed (the disk was full) is started again, at most every 30 s; one you stop with `recording.stop()` stays stopped until `record` is called again. Replaces an earlier `record`. Returns the status |
| `unattended.reconnect(every=30.0)` | every `every` seconds (at least 1) connect again each source that is in the `error` state (failed, not retrying) - when it connects at start or was up since the application began; a source you disconnected on purpose is left alone |
| `unattended.stop(which=None)` | stop `"record"` (the recording that runs is finished), `"reconnect"`, or both; returns what was stopped |
| `unattended.status()` | `{"record": ..., "reconnect": ...}`, None for what is not running. `record`: `name`, `every_hours`, `keep`, `recording` (its state), `path` (the current folder), `rolled` (roll-overs so far), `removed` (old recordings deleted), `recordings` (the folders this call made that still exist), `last_error`; `reconnect`: `every`, `attempts`, `states` (source id to state) |

```bash
python -m app --serve --record rig --record-every 24 --record-keep 14 --reconnect 30
```

```python
import ampersift as ap

ap.unattended.record("soak", every=6, keep=8)         # six-hour recordings, the newest eight kept
ap.unattended.reconnect(every=60)
# ... the script may end: both go on until ap.unattended.stop() or the application closes
```

## Workspace (`ap.workspace`)

These need the application window (`ScriptError` otherwise) and run on the GUI thread. A card has an id; `PanelInfo` has `id`, `type`,
`title`, `tab`.

| Call | |
|---|---|
| `workspace.tabs()`, `workspace.current_tab()` | tab names |
| `workspace.presets()`, `workspace.panel_types()` | the ready-made layouts and the kinds of card (`{key: description}`) |
| `workspace.open_tab(preset, arg=None)` | show a ready-made tab (`"dashboard"`, `"sweep"`, `"scope"`, `"widgets"`, `"scripts"` ...), the open one or a new one; `arg` is a source id for a tab of one device |
| `workspace.new_tab(name="", preset="empty")`, `workspace.select_tab(tab)`, `workspace.close_tab(tab)` | a tab by name or position; `new_tab` always makes one |
| `workspace.hide_to_tray()`, `workspace.show_window()` | hide the main window to the system tray, as the header's tray button does - the acquisition and the script go on, standalone tab windows stay; returns whether it went to the tray (no tray on the desktop: it is only minimized) - and bring it back |
| `workspace.move_panel(panel, tab)` | move a card to another tab (name or position; a standalone tab too) - the card itself, with its settings and any unsaved work, put next to that tab's last card (the card menu's *Move to tab*); returns its new `PanelInfo` |
| `workspace.standalone(tab=None, on=True)` | make a tab (default the current one) a window of its own - the tab menu's *Standalone* - or with `on=False` put it back among the tabs; returns whether it is a standalone window afterwards (one tab always stays in the main window). A standalone tab is still listed by `workspace.tabs()`, found by name and saved with the layout; `select_tab` raises its window |
| `workspace.tab(name="", preset="empty")` | the tab called `name`, made (and shown) when there is none, found again at the next run; `""` is the tab the script runs in; returns the name |
| `workspace.panels(tab=None)`, `workspace.add_panel(panel_type, tab=None, **config)`, `workspace.remove_panel(panel)` | cards; the keywords of `add_panel` are the card's saved options (`title=`, `source=` ...); `add_panel` adds a card every time it is called |
| `workspace.panel(panel_type, tab=None, **config)` | the card of that type and `title=` (default: the type's own title) the tab already has - its options replaced by the keywords given, the rest left as the user set it - else a new one; see [Running again](#running-again-tabs-and-cards-are-reused) |
| `workspace.plot(title="", tab=None, x_label="", y_label="", log_x=False, log_y=False, reuse=True)` | a *Script Plot* card, as a `Plot`: a plot of data the script draws, see [Plots of your own data](#plots-of-your-own-data); the tab's card of that title is reused (emptied) unless `reuse=False` |
| `workspace.eye(scope, channel="CH1", ...)`, `workspace.eye_metrics(card)` | the live *Eye Diagram* card of a scope (found again at the next run) and what it measures, see [Eye diagrams](#eye-diagrams) |
| `workspace.screenshot(path, panel=None, tab=None)` | a PNG of a card, a tab or the whole window; returns the full path written (path rules as for exports) |
| `workspace.status(text)` | a status message |
| `workspace.getting_started(show=True)` | the first-run checklist (*Help ▸ Getting started*) as a list of steps `{"key", "title", "hint", "done", "optional", "action"}`: `device` (a source exists), `connect`, `data` (a source delivered), `marker`, `record`, `script` (a Scripts card is open or a script ran), `automate` (remote control or a publisher runs; optional). The application ticks the steps itself and a step that was done stays done. With `show` the checklist window opens; without a window only the list is returned |
| `workspace.layouts()`, `workspace.save_layout(name)`, `workspace.load_layout(name)`, `workspace.delete_layout(name)`, `workspace.reset_layout()` | saved workspaces (*View ▸ Workspaces*); loading or resetting replaces every tab, the Scripts tab that runs the script included, which stops it |
| `workspace.layout(tab=None)`, `workspace.arrange(tab, layout, missing="error")` | where the cards of a tab sit, `{title: (left, top, width, height)}` as shares (0 to 1) of the tab, and the same dict in to place them (a card by id, title, the name a script gave it, or its type when the tab has one card of that type - `"scripts"` for the editor, whose title changes with its file; the rectangles tile the tab with straight cuts; a card that is not named goes in a row below; nothing is destroyed; the cards of a row are sized together). `missing="ignore"` skips a card the tab does not have instead of raising `ScriptError`. `layout` shows a tab that is not shown for the measuring |
| `workspace.layout_script(tab=None, path=None)` | the source of a script that builds a tab again - its cards with their options and `arrange` with where they sit; with `path` it is also written to that file; returns the text. The tab menu's *Export layout as script...* does the same, see [A tab as a script](#a-tab-as-a-script) |
| `workspace.layout_into(script, tab=None)`, `workspace.layout_into_file(path, tab=None)` | a script's text with the arrangement of a tab as it is now written into the dict of its `workspace.arrange` call (a script without one gets a call before its first loop, or at the end); the file form saves the file in place and returns the new text. The Scripts card's *Layout ▾ ▸ Save the tab's layout into this script* does it for the script in the editor, see [Keeping the layout you made by hand](#keeping-the-layout-you-made-by-hand) |
| `workspace.select(card, t0, t1)`, `workspace.selection(card)`, `workspace.clear_selection(card)` | the window selected on a chart card, as a Shift+drag selects it: its statistics show under the chart (see [Selecting a window](#selecting-a-window)); `selection` returns `{"window": [t0, t1] or None, "statistics": {trace: text}}` |
| `workspace.card_menu(card)` | the entries of a card's ⋮ menu that belong to the card (device, channels, every setting of its toolbar) as the user sees them |
| `workspace.pause_display(paused=True)`, `workspace.live_window(seconds)`, `workspace.downsample(factor)`, `workspace.focus(source)` | the live displays: freeze them, how much recent data they show, down-sampling, the device the cards follow |

### Running again: tabs and cards are reused

A script that builds a dashboard is run again and again; it should not add the same cards at every run. `workspace.tab(name)` finds the tab
of that name (or makes it once), `workspace.panel(type, tab=..., title=..., **options)` finds the card of that type and title in the tab (or
adds it once) and gives it the options passed, and `workspace.plot(title, tab=...)` finds the plot card of that title (and empties it). What the
user changed in a card - its size, its place, the options the script does not pass - stays. The examples that put cards in the window start
with one line you can edit, `TAB = "Scope gauges"`: a tab name, or `""` for the tab the script runs in (the Scripts tab, next to the editor).

```python
import ampersift as ap

TAB = "Scope gauges"                                  # "" would put the cards next to the editor
tab = ap.workspace.tab(TAB)                           # made the first time, found at every other run
swing = ap.signal("CH1 peak to peak", unit="V")
ap.workspace.panel("w_gauge", tab=tab, title="Amplitude", keys=[swing.key])      # not added once more
ap.workspace.plot("Scope capture", tab=tab)                                        # the same plot card again
```

A card is told from another by its type and the name the script gave it - the `title=` of `panel` / `plot` - which the card remembers (and
saves with the layout) when the title it shows changes: a script that retitles its plot (`plot.labels(title=...)`) or a user who renames a card
still finds it. So two cards of one type in a tab need two names. `add_panel` and `plot(reuse=False)` always add.

### A tab as a script

Arrange a tab by hand - cards added, resized, dragged next to each other - then **right-click its tab ▸ Export layout as script...** (or
`ap.workspace.layout_script(tab, path)`). The file is a script that builds the same tab: `ap.workspace.tab(TAB)`, one `add("w_gauge", tab=tab,
title="...", keys=[...], ...)` per card with its saved options, and `ap.workspace.arrange(tab, {...})` with where each card sits. Run it again and
the cards are found by type and title, not added once more; edit it, or paste the lines into a script of your own (the examples that make a
dashboard are written the same way). The dialog starts in `<config dir>/scripts`, where *Tools ▸ Scripts ▸ Open...* looks.

```python
import ampersift as ap

TAB = "PGA460"
tab = ap.workspace.tab(TAB)
add = ap.workspace.panel
add("script_plot", tab=tab, title="Echo data dump, preset 2", x_label="distance (m)", y_label="amplitude")
add("w_readout", tab=tab, title="Nearest object, preset 2", keys=["Script · Nearest object, preset 2"])

ap.workspace.arrange(tab, {
    "Echo data dump, preset 2": (0, 0, 1, 0.62),            # (left, top, width, height) as shares of the tab
    "Nearest object, preset 2": (0, 0.62, 1, 0.38),
})
```

What is written, and what is not: every card's saved options that are plain data (a card's `to_config`; a Scripts card is not rebuilt - its text is
yours, not a layout - but it keeps its place: `arrange` names it `'scripts'` with `missing="ignore"`, so running the exported script in the tab that has the
Scripts card leaves that card where it was, and in a tab without one the others fill its space; what is not plain data or very long is skipped, with a comment saying so); sources and channels by the ids they had, so a
layout moved to another bench needs its `keys=` / `source=` changed; two cards of one type and title get " 2" ... so a script can tell them apart.
The arrangement is measured from the docks on screen, so minimised or floating cards are left out of `arrange` and a tab that has never been shown
is shown briefly for the measuring; cards that were tabbed together, or that no straight cut separates, are placed side by side. The exported
file runs from the Scripts tab (it uses the window).

### Keeping the layout you made by hand

A script that builds its tab (the examples that draw charts do) ends in an `ap.workspace.arrange(tab, {...})` call, and every run puts the cards
back where that dict says - so a tab you rearranged by hand is reset at the next run. Rearrange it, then choose **Layout ▾ ▸ Save the tab's layout
into this script** in the Scripts card (`ap.workspace.layout_into(text)` / `layout_into_file(path)` for a script of your own): the rectangles of the
dict are replaced by where the cards are now, and the next run keeps them.

- The tab is the one the script builds - its `TAB = "..."` setting (or its first `workspace.tab("...")`) - or, for `TAB = ""`, the tab the Scripts
  card is in. A script that has not run yet has no such tab: run it first.
- The text changes in the editor, one undo step (Ctrl+Z), and nothing else in the script is touched; saving the file is yours (*Save*, or *Save as...*
  for a script that has no file yet).
- The cards the dict names keep their names; the cards that are in the tab but not in the dict are added (the Scripts card as `"scripts"`, which is
  found by its type); names of cards that are not in the tab (or are minimised or floating) are left out, and the console says which.
- A script without an `arrange` call gets one - `ap.workspace.arrange(tab, {...}, missing="ignore")` - just before its first loop at the top level (a
  script that runs until stopped would never reach the end), else at the end.
- Proportions are kept, not pixels: the same layout fills a larger or smaller window, and a card that cannot get smaller than its minimum size may end up a little
  bigger than saved.

### Selecting a window

Shift+drag on any chart selects a window, and the statistics of it appear in a quiet line under the chart: for every trace its minimum, mean,
maximum, standard deviation and peak to peak (the current chart adds the charge; the logic chart says how long an input was high and how
often it changed). It works on the current, instrument, logic and histogram charts, on the line, step, scatter, area and strip plot widgets
and on the *Script Plot*; *Selection ▸ Statistics of the selection* in the card's menu switches the line off (`selection_stats=False` in
`add_panel`). `workspace.select(card, t0, t1)` makes the same selection from a script - the times are the chart's own: session seconds on the
time charts, seconds relative to now (`-6, -2`) on the plot widgets, the X of the data on a script plot - and `workspace.selection(card)` reads
it back. The numbers of one channel come from `channel.stats_between(t0, t1)`.

```python
import ampersift as ap

meter = ap.add_device("meter", simulated=True, connect=True)
card = ap.workspace.panel("w_plot", title="Meter")      # a plot widget: its times are seconds relative to now
ap.sleep(5)
ap.workspace.select(card, -4, -1)                       # the four seconds that ended one second ago
print(ap.workspace.selection(card)["statistics"])       # {"Meter · DCV": "min ... mean ... max ..."}
print(ap.channel(meter, "DCV").stats_between(-4, -1))   # the numbers behind it
```

### Plots of your own data

The widget cards plot *channels* - the numbers a device produces. What a script computes or captures - an oscilloscope frame, a spectrum, the
wake-ups found in a current trace - goes into a **Script Plot** card, in the look of the plot widgets: `workspace.plot(...)` adds one to a tab
and returns a `Plot`. The mouse zooms and pans it, a double-click (or *Fit*) shows everything again, the header has *Log X* / *Log Y*, and the
card can be moved, floated, minimized and copied as an image like any other. What was drawn is not saved with the layout (its titles are).

| `Plot` | |
|---|---|
| `plot.line(name, x, y=None, color="", width=1.5, symbols=False)` | draw the trace `name` - `y` against `x` (one argument: against 0, 1, 2 ...); drawing a name again replaces it; `width=0` with `symbols=True` marks points; NaN breaks the line |
| `plot.frame(frame, channels=None, unit="ms")` | an oscilloscope frame (`scope.wait_frame()`): a trace per channel in volts against time from the trigger, in the colours of the Oscilloscope card; the next frame replaces it - a live display |
| `plot.labels(title=None, x=None, y=None, only_empty=False)` | the card's title and the axis titles |
| `plot.log_axes(x=None, y=None)`, `plot.fit()` | logarithmic axes; show all the data |
| `plot.select(x0, x1)`, `plot.selection()`, `plot.clear_selection()` | the window selected on the plot (Shift+drag) and the statistics of every trace in it, see [Selecting a window](#selecting-a-window) |
| `plot.remove(name)`, `plot.clear()`, `plot.traces()` | the traces |
| `plot.screenshot(path)`, `plot.close()` | a PNG of the card (the full path comes back); close the card |

```python
import ampersift as ap

scope = ap.add_device("scope", simulated=True, connect=True)
scope.run()
plot = ap.workspace.plot("Scope capture")          # a card in the current tab
for _ in range(10):
    plot.frame(scope.wait_frame(timeout=5))        # a live display: each frame replaces the last
plot.line("threshold", [-2.5, 2.5], [1.5, 1.5], color="#ff5d73", width=1)
scope.stop()
```

## Profiles (`ap.profiles`)

The sources and UART rules saved under a name (*Acquisition ▸ Profiles*): `profiles.names()`, `profiles.save(name)`,
`profiles.load(name)` (replaces the present sources, returns the names it made, connects nothing), `profiles.delete(name)`.

## Raw access

`ap.context()` is the application context (`AppContext`: sessions, the sync bus, settings), `ap.manager()` the `SourceManager` and
`ap.call_gui(fn, *args)` runs `fn` on the GUI thread. Everything the module does is built on them; use them for what it does not cover.
The stores (`context().live.streams`, `.series`, `.scopes`, `.log`, `.events`) are thread safe to read from a script; Qt objects are
not - reach them through `call_gui`.

## Examples

*Examples ▾* in the editor holds runnable samples in categories (`app/scripting/examples/`, one module per category; each is run
by `tests/test_scripting.py`). They add the simulated devices they need, so they run without hardware; the read-only ones use your own
PPK2 or UART when the sidebar has one. Those that switch outputs always make simulated devices - point them at your own instruments on
purpose. Pick one, run it, change it.

*PGA460 - nearest object and echo dump from the debug UART* is the exception that reads a real board: its `PORT` defaults to `"COM6"` (the debug UART at 921600 bit/s), so it opens that
port when run as it is - set `PORT = ""` (and `UART` / `LOG` as you like) to replay its built-in sample without hardware, which is how the tests run it.

| Category | Examples |
|---|---|
| Getting started (9) | Hello - list the devices · One simulated device of every kind · Logging, session time and waiting · Errors - refusals, what to catch, cleanup · Connections - automatic, explicit and strict · Threads - watch a value while the script works · Files - write results and read them back · Raw access - the context, the manager, the GUI thread · Stopping - a loop that ends when you press Stop |
| PPK2 and Otii Arc (16) | PPK2 - average current over three seconds · PPK2 - find the wake-ups and the charge of each · PPK2 - sleep current, active current and duty cycle · PPK2 source mode - energy at two supply voltages · PPK2 source mode - current at several supply voltages · PPK2 - compare two windows · PPK2 + UART - the charge of each wake-up cycle · PPK2 - battery life from the average current · PPK2 - power states: where the current goes · PPK2 - battery runtime from a real battery model · PPK2 - the duty cycle: period, jitter and the average cycle · PPK2 - what does each event cost in energy? · PPK2 - what if the radio were on half as long? · PPK2 - live current monitor until you press Stop · PPK2 - mark every time the current is too high · Otii Arc - supply voltage and current |
| UART logs (7) | UART - wait for a line and time it · UART - count the wake-ups in four seconds · UART - tail the log and count the levels · UART - event rules turn lines into events · UART - parse the log yourself · UART - how long is the device awake? · UART - export the log to a CSV file |
| Oscilloscopes (17) | Oscilloscope - capture and measure a frame · USBscope50 - reference output and trigger · Oscilloscope - average several captures · Oscilloscope - single shot · Oscilloscope - trigger on a falling edge · Oscilloscope - autoset · Oscilloscope - two channels · Oscilloscope - save a frame and read it back · Oscilloscope - spectrum of a frame with numpy · Oscilloscope - levels and noise from the samples · Oscilloscope - the timebase and the sample rate · Oscilloscope - eye diagram: height, width and jitter · Oscilloscope - eye mask test: pass or fail and the margin · Oscilloscope - limit test, statistics, a sweep and a log · Oscilloscope - golden waveform mask: pass or fail a whole waveform · Oscilloscope - a test sequence with an HTML report · Oscilloscope - what each model has |
| Supplies, meters, attenuator, chamber (10) | Power supply - set, read, sweep · Power supply - ramp the voltage and tabulate the readings · Power supply - current limit and setpoints · Power supplies - power up and down in sequence · Multimeter - statistics of ten readings · Multimeter - log readings to a CSV file · Multimeter - change what it measures · Attenuator - set channels and read them back · Attenuator - step the loss and read a meter · Chamber - setpoint, start and read the temperature |
| Sweeps (7) | Sweep - list what can be swept · Sweep - a program from text, with progress · Sweep - build a program from steps · Sweep - pause, resume and stop · Sweep - an attenuator, every channel · Sweep - several programs one after another · Sweep - check a program without running it |
| Recording and events (7) | Record - markers, UART, statistics, export · Record - while a supply is on · Record - open the recording again and read it · Record - pause and resume · Record - export a window as a new recording · Record - list the recordings folder · Events - markers, annotations, filters and waiting |
| Channels, data and export (8) | Channels - every number the application has · Channels - a window as a numpy array · Channels - an ASCII chart of the current · Channels - a table of the statistics of everything · Channels - wait until a reading passes a value · Channels - a rolling average of a reading · Export - several sources to CSV files · Export - results as JSON |
| Window (15) | Workspace - open tabs, add a card, take a picture · Workspace - a dashboard for one device · Workspace - save the layout, then delete it · Workspace - a picture of every tab · Workspace - pause the displays, change what they show · Oscilloscope - the live display of a scope in its tab · Plot - a captured frame in a plot card · Plot - a live scope display from a loop · Plot - the spectrum of a capture on log axes · Plot - the PPK2 current with the wake-ups marked · Gauge - a scope measurement on a gauge widget · Gauge - a battery level in percent on a radial meter · Widgets - a dashboard of a scope's measurements · Real scope - live plot, gauge and readout · Eye diagram - a live eye card for a scope |
| LuxProbe (5) | LuxProbe - read the simulated panel · LuxProbe - wait for a lamp and follow a value · LuxProbe - define regions from a script · LuxProbe - decode a picture without a device · LuxProbe - teach a lamp and save the picture with the values |
| Ultrasonic sensor (1) | PGA460 - nearest object and echo dump from the debug UART |
| Recipes (12) | Recipe - brown-out test: step the supply down, watch the current · Recipe - test matrix: supply voltage x attenuation · Recipe - how long from power-on to the first log line? · Recipe - a logger (four seconds here, make it hours) · Recipe - watchdog: stop a sweep when the current is too high · Recipe - capture the scope when the current spikes · Recipe - profiles: save the sources, change them, load them back · Recipe - self-test: one call on every kind of device · Recipe - the scope frame and the current at the same moment · Recipe - a CI check: limits on the current, a JUnit report · Recipe - publish the numbers to Prometheus and MQTT · Recipe - write a report of a measurement |

A longer one - a supply sweep recorded with a marker per step and the result exported:

```python
import ampersift as ap

psu, ppk = ap.psu("Bench PSU"), ap.ppk2("PPK A")
ap.recording.start("brownout")
try:
    psu.set_current_limit(0.1)
    psu.output(True)
    for volts in (3.3, 3.0, 2.7, 2.4, 2.1):
        psu.set_voltage(volts)
        ap.marker(f"{volts} V")
        ap.sleep(5)
        s = ppk.stats(seconds=4)
        ap.log(f"{volts:.1f} V: {s['mean'] * 1e6:.1f} uA, max {s['max'] * 1e3:.2f} mA")
finally:
    psu.output(False)
    ap.recording.stop()
ap.export.csv(ppk, ap.recording.folder() / "brownout_current.csv", seconds=25, mode="envelope")
```

## Adding a feature: the checklist

Whenever you add a device, a method of `SourceManager` or `AppContext`, a scope command, a card or a setting:

1. **Expose it** in `app/scripting/`: a method of the device class in `devices.py` (a new kind of source: a class, its entry in
   `CLASS_FOR_KIND`, `PARAMS_CLASS` and `DEFAULT_NAMES`), a function in the namespace that fits (`sweep`, `recording`, `export`,
   `workspace`, `rules`, `profiles`) or a new module registered in `api.SUBMODULES`. The facade calls the manager / context / storage method
   the UI calls; it adds units, names, waiting and error translation (`device_call`), not logic. A call that touches Qt goes through
   `host.call_gui`; any call starts with `current_host()` (that is what makes it a stop point). A device method decides what it does with a
   device that is not connected: `@needs_connection` (connects it first, or says how to; `ready=` waits for the first reading of a reader)
   for a command or a live reading, `NEVER_CONNECTS` / `DELEGATES` in `devices.py` for what only looks at what is known or saves
   settings - and a row in [Connections](#connections). `tests/test_scripting_coverage.py` fails for a method that is neither.
2. **Cover it** in `app/scripting/coverage.py`: the manager / context method, scope command or feature, with the `ampersift` call that
   exposes it. Only when it truly cannot be scripted, a waiver - `"not scripted: <reason>"` - which a reviewer can see.
3. **Document it** here, with the signature and what it returns (`tests/test_scripting_coverage.py` fails when a public name is missing).
4. **Test it** in `tests/test_scripting.py` against the simulated source (and `tests/test_scripting_ui.py` if it touches the window).
5. Add an example to the category module of `app/scripting/examples/` when it is something people will want to start from.
6. The [control API](CONTROL_API.md) serves the whole module to other programs, so a new function or method is reachable there as it is. Decide
   whether it only *looks*: then add its name to `READ_FUNCTIONS` (a function, as `"workspace.panels"`) or `READ_METHODS` (a method of a handle)
   in `app/control/rpc.py`, so that a read-only connection may use it; anything left out is refused to read-only connections - the safe default.

New cards need nothing more: `workspace.add_panel` takes every type of `workspace.PANEL_TYPES`.

## Not yet scripted

Waived in `coverage.py` with the reason: the **battery simulation** (reachable through `ap.context()`), the **logic inputs** D0-D7 of a PPK2
and logic edge detection, **compare windows / histograms / correlation** (plain Python in `app/analysis`), **importing external events**,
the sidebar's **automation buttons** (a script can run commands with `subprocess`) the **LuxProbe card's modes and mouse tools** (a script edits the same profile with `set_corners()`, `add_region()` and `set_profile()`) and the **browser view** (a startup option).

## Status

Verified against simulated devices only (`tests/test_scripting.py`: the runtime, every kind of device, scopes including the USBscope50's
simulated profile with its reference output and trigger, channels, events, sweeps, recording, export, rules, profiles and every example;
`tests/test_scripting_ui.py`: the tab, editor, console, Run / Stop, files and layout persistence). The calls reach real instruments the way
the control cards do; none of it was run against real hardware from a script.
