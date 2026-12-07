# Ampersift - multi-device PPK2 power profiling and UART analysis

*Ampersift is the product name. The Python package is `app`; settings live in `%APPDATA%\ippk` and are configured with `IPPK_*` environment variables.*

A desktop tool for debugging low-power firmware: record current from **several Nordic PPK2s** and log text from
**several UARTs** at the same time on **one synchronised timeline**, then investigate spikes, wake-ups and unexpected
consumption by clicking between the current trace and the log.

* **Any number of PPK2s and UARTs**, each with its own name, colour, settings and lifecycle. One device failing,
  stalling or being unplugged does not touch the others.
* **Dashboard workspace**: a dark, frameless, card-based UI - device sidebar with **Automation buttons** (your own shell
  commands), tabs in a *Tabs* menu (Main Analysis, Battery Test, Wakeup Analysis, Comparison, Logic View, Devices, Voltage
  Control), and cards for current, current histogram, UART log, logic signals, statistics, device control, voltage
  control, comparison, time selection and markers. Every card can be moved, resized, floated, **minimized** (to a tray),
  **maximized** and copied as an image; layouts are saved and restored.
* **Browser view**: run it `--headless` on one computer and use it from a browser on the network, with a password
  (optionally HTTPS) - see *Browser view*.
* **Qoitech Otii Arc / Arc Pro** as a power source next to the PPK2 (through the Otii application) - *not tested on a real Arc*,
  see *Qoitech Otii Arc / Arc Pro*.
* **Bench instruments next to the PPK2s**: multimeters (**OWON XDM1041**, **Keithley DMM6500**), power supplies (**OWON SPE6053**,
  **Korad KD3005P**, **East Tester ETP3005A** and the other ETP3000A models) and the **Mini-Circuits RC4DAT / RC8DAT RF attenuators** (4 or 8
  channels, the whole family) are devices too - their readings are recorded on the same
  timeline, drawn in their own chart cards and saved in recordings; a supply is controlled from a card and can be swept (its voltage or
  current limit follows a program), the attenuator's channels are set from a card of their own and can be swept too.
  *Not tested on the real instruments* - see *Bench instruments* and Status.
* **UNI-T UTG932E function generator** (USB, LAN or VISA): a *Function Generator* card with full control of both channels - waveform (sine,
  square, pulse, ramp, arbitrary, noise, DC), frequency, amplitude (Vpp / Vrms / dBm), offset, phase, duty, symmetry and edge times, AM / FM / PM / FSK
  modulation and linear / log sweep, load, invert, sync, voltage limits - plus the channel phase mode, the frequency counter, key lock, backlight and
  factory settings, and a preview of what the channels put out; built from the Oscilloscope card's widgets. The frequency and amplitude it is set to are
  recorded on the timeline like any instrument's readings, switching an output is an event, and `ap.funcgen()` drives it from a script. Connecting only
  reads - an output is on only when you switch it on. *Not tested on a real generator* - see *Bench instruments*, `docs/protocols/unit-utg932e.md` and Status.
* **Vötsch VT 4002 climate chamber** (RS-232): live temperature and setpoint on the timeline, setpoint / start / stop from a card, and
  the **Temperature Chamber Control** panel runs temperature programs (steps, ramps, wait-for-temperature) the way the Sweep runs
  voltage programs (and the chamber's setpoint is a Sweep target too). *Not tested on a real chamber* - see *Climate chamber*.
* **OWON VDS1022 / VDS1022I, Hantek 6022BE / 6022BL and Tektronix DPO4034 oscilloscopes**: an *Oscilloscope* card with a scope display
  (two channels plus external trigger on the OWON, four channels on the Tektronix, edge / slope / pulse triggers, roll mode, cursors,
  measurements, math, FFT, UART / I2C decoding), recording of its frames and live control of every setting. The OWON and the Hantek are
  driven **natively over USB** by the application itself, the Tektronix through **PyVISA** (USB-TMC or Ethernet). The Hantek driver
  has been exercised on a **real 6022BE** (rates, ranges, triggers, roll, calibration - see
  [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md)); the OWON and the Tektronix are *not tested on a real scope*.
  Windows scopes need the WinUSB driver bound to them once with Zadig, see [docs/HANTEK_WINUSB_SETUP.md](docs/HANTEK_WINUSB_SETUP.md).
  The **Elan USBscope50** scope is also supported natively over its CP210x COM port (single channel, 50 MSa/s, 3000 points; the
  protocol was recovered from the vendor DLL and live-confirmed - see [docs/protocols/usbscope50.md](docs/protocols/usbscope50.md)).
  Its frames are currently delivered free-running while the trigger configuration, AC/GND coupling and the volts calibration are
  being reproduced at the bench, and the scope then says so in its device info.
* **LuxProbe** reads **displays, lamps, dials, counters and clocks with a camera** and publishes what it reads as device properties - 7- and 14-segment displays,
  LCD / OLED text, status lamps (on / off / blinking, colour), rolling counters, **digits with no set-up at all** (a built-in neural network finds and reads 7-segment, LED, LCD and printed digits, trained on drawn digits only; neural digit / pointer model files of your own work too), pressure gauges and other dials, analog clocks - to the same channels, cards, recordings,
  scripts, control API, Prometheus and MQTT as any instrument. Its card has a **DEFINE** mode (a 4-point perspective warp of the hardware plane, regions drawn on it, a decoder and
  its settings per region, teaching) and a **RUN** mode (the live picture with the values painted over it at 60 % opacity); frame accumulation reads scanned displays, adaptive
  thresholding copes with glare; decoders are plugins. The vision core is numpy only (OpenCV optional); the camera is chosen in the device's settings (Qt, OpenCV or a
  picture file) and a simulated panel needs none. *Not tested with a real camera or real displays* - see [docs/LUXPROBE.md](docs/LUXPROBE.md).
* **Sweep** (formerly *Voltage Control*) steps, ramps and repeats **anything sweepable**: the voltage of a PPK2 (source mode), an Otii Arc or a
  power supply, a supply's current limit, the attenuation of one attenuator channel or of all channels, a climate chamber's temperature. Program it as a
  staircase over time - for example `2V 200min, 3V 10min, 1V 10s`, `0 dB 30s, ramp 40 dB 2min` or `25C 10min, ramp 85C 45min, settle 1C` -
  by typing it, filling a table, or dragging steps on a graph. Steps can ramp, the program can repeat or end by returning to the first
  value / switching the device off, and every step is marked on the charts (supply-voltage steps are used for the energy figures).
  See [docs/SWEEP.md](docs/SWEEP.md). *Not tested on real devices* - see Status.
* **Widget library** (28 cards, *View ▸ Add panel ▸ Widgets - …*, or the ready-made **Widgets** tab): indicators (digital and large numerical
  readouts, arc / semicircle / needle gauges, radial meters, level indicators and progress bars, channel status), plots (multi-channel,
  step, scatter, area and stacked area, strip chart, a sweeping waveform display, XY, bar, stacked bars, pie / donut, heatmap, correlation matrix),
  analysis (FFT / frequency spectrum, spectrogram, waterfall, value histogram, peak detection, signal statistics) and monitors (live channel
  table, timestamped data log, hex viewer, decoded messages, packet inspector with sum8 / xor8 / CRC-16 checks). They show the current of a PPK2 / Arc,
  every channel of the bench instruments and **the numbers found in UART lines** (`temp=23.5`, JSON objects, comma separated values,
  `MEAS,3.286,124.5`). Channels, window and options are chosen in each card's menu and saved with the layout. See
  [docs/WIDGETS.md](docs/WIDGETS.md). *Simulated devices only.*
* **Scripting** (*Tools ▸ Scripts*): a tab with a Python editor (syntax highlighting, line numbers, find, save / open, the text kept with the
  layout) and a console. A script does `import ampersift` and drives the application - sources and instruments (PPK2, Otii Arc, UART,
  multimeter, supplies, attenuators, chamber, the oscilloscopes with their trigger and settings, the USBscope50's reference output), the
  Sweep engine, recording, markers and annotations, channel data, exports and the window's tabs and cards - on a thread of its own, so the
  interface stays responsive; Stop ends it. Every new feature must also be exposed to scripting, with documentation and a test. See
  [docs/SCRIPTING.md](docs/SCRIPTING.md). *Simulated devices only.*
* **Automation and integration**: a window with **one tab or one card only** (`--tab`, `--panel`), scripts **without a window** (`--run`), a
  **WebSocket control API** (JSON-RPC 2.0: `--api`, `--serve`, *Tools ▸ Remote control*) that lets another program or a script on another computer do
  everything a script can - see *Install*. **Capture on event**: rules that capture the oscilloscope when a current spike, a reading or a UART line
  happens. **Scope automation**: limit tests with pass / fail (the *Scope Limit Test* card), statistics, sweeps of a setting and logging
  (`ampersift.scopetest`). **Eye mask test** on the Eye Diagram card. **Power States**: the distinct currents of a device, energy per state,
  battery life, what-if and A / B comparison. *Simulated devices only.*
* **Battery Simulation** (PPK2 source mode, Otii Arc or a power supply): the instrument behaves like a battery built from the
  datasheet - its voltage follows state of charge, load current, internal resistance and the temperature of an external sensor - while
  the tab shows how long the DUT has run and how long it is expected to run. Models come from a built-in library (HCB CP502440 first),
  from a guided **datasheet import** (PDF -> LLM interpretation -> review) or by hand, and every number says whether it came from the
  datasheet, a graph, an estimate or the user. *Simulated and unit-tested only, not tried on real hardware* - see *Battery simulation*.
* **A card per device**: the *Devices* tab (or a device's `⋮ ▸ Open dedicated cards`) gives each PPK2 its own chart,
  statistics and control card and each UART its own log card - pinned to that device.
* **Synchronised investigation**: click a UART line → its timestamp is marked on every synced chart; click a chart
  point → the nearest UART lines of every source are listed and selected; shared cursor, zoom and pan; sync groups
  decide who takes part.
* **Power analysis**: peak-preserving real-time charts (linear or log current axis), exact statistics over any
  window, charge, energy, sleep and active current, peak detection, automatic sleep/active periods, markers,
  annotations, window comparison across recordings. Every number is tagged *measured*, *computed* or *estimated*.
* **Logic inputs**: the PPK2's eight logic inputs (D0-D7) are captured with every sample and drawn as digital lanes
  aligned with the current; edge detection; correlation of edges / UART pattern hits / markers with current spikes and
  nearby log lines; external event import; protocol-decoder extension point.
* **Recording and replay**: documented, versioned, crash-recoverable format; replay with synchronised chart and log;
  CSV / JSON / "window as new recording" export.
* **Reliable by construction**: the PPK2 serial port is read in its **own process** (a busy UI cannot make the USB
  buffer overflow), bounded queues and buffers, exact accounting of dropped samples, stall detection, automatic
  reconnect, clean shutdown. The refresh rate adapts to what the display can paint.

## Status - what has and has not been verified

| | Result |
|---|---|
| Automated tests | `python -m pytest` (~30 min: the memory and UI tests run real-time simulations) - acquisition, concurrency, fault isolation, synchronisation, calculations, recording / recovery, export, UI interaction (cards, annotations, automation, sweep, window chrome, bench instruments, the Scripts tab), scripting (runtime, the `ampersift` module against simulated devices), reader process, Nordic parity, browser view, memory, settings |
| Simulation | deterministic firmware scenario (sleep/active, radio bursts, spikes, anomalies) with multiple independent traces, correlated UART streams, timestamped events, **disconnect/reconnect, silent sample loss, delivery stalls** |
| **Real PPK2 (tested)** | one PPK2 on COM4, **ampere mode**, ppk2-api 0.9.2 - see [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md): connects, reads calibration, 99.9-100.0 kSa/s, numpy decoder identical to the library on real bytes, sample counter present, end-to-end record → reopen → analysis. **The whole dashboard on the real device** (offscreen; default, device-tab, `Devices`-tab and 2560x1400 layouts, recording on): **100.0 kSa/s, 0 samples lost** |
| Compared with Nordic's source | the sample decoding (bit fields, calibration formula, spike filter), the calibration-text rules and the regulator command bytes agree with `pc-nrfconnect-ppk` - see [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md) |
| **Real Hantek 6022BE (tested)** | one 6022BE on Windows 11, 2026-10-20 - see [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md) and [docs/HANTEK_WINUSB_SETUP.md](docs/HANTEK_WINUSB_SETUP.md): the two-identity WinUSB setup (Zadig, once per USB id: `04B4:6022` before and `1D50:608E` after the firmware loads), automatic firmware upload, all rates 16 MSa/s .. 1 kSa/s and the 100 Sa/s decimation, all six ranges, both channels, probes, rise/fall triggers with auto/normal/once sweeps, roll mode, autoset, zero calibration; one driver bug (a pending force trigger wiped by the stream start) found and fixed; `tools/hw_hantek.py`: 30 of 30 frames |
| Scripting, control API, capture rules, eye mask, power states, scope limit test | automated tests against simulated sources (`tests/test_scripting*.py`, `test_control.py`, `test_launch.py`, `test_capture*.py`, `test_eye_mask.py`, `test_power_states*.py`, `test_scope_test*.py`); the faster DPO4034 driver, the eye card, the mask tests, capture rules with a real scope, the control API over a network or TLS, the Prometheus / MQTT publishers against a real broker and the rolling recording over days are **not yet tried on real instruments or servers** (`tools/hw_features.py` is the read-only check to run first) |
| LuxProbe | automated tests against a virtual panel photographed by a virtual camera (a tilted, noisy, unevenly lit picture with a reflection and a scanned display), fake camera back ends and the simulated device (`tests/test_luxprobe_*.py`); **real cameras and real displays are untested**, as are the Tesseract and ONNX text engines, real displays for the built-in digit network (trained and tested on drawn digits only) and real neural meter model files (only hand-made stand-ins are tested) and the OpenCV speed-up (`tools/hw_luxprobe.py` is the read-only check to run with your camera) - see [docs/LUXPROBE.md](docs/LUXPROBE.md) |
| **Not tested on hardware** | **the Qoitech Otii Arc / Arc Pro** (drivers verified against a simulated Otii and stand-ins for the client package, the direct Arc serial port and `otii_core.exe`), **the OWON XDM1041 multimeter and SPE6053 power supply, the Keithley DMM6500, the Korad KD3005P, the East Tester ETP3005A, the Mini-Circuits RC4DAT / RC8DAT attenuators, the UNI-T UTG932E function generator, the Vötsch VT 4002 climate chamber and the OWON VDS1022 / VDS1022I and Tektronix DPO4034 oscilloscopes** (drivers verified against simulated links; see [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md)); source-meter mode, **driving the supply voltage** and DUT power switching (the Sweep card); two or more PPK2s at once; real unplug/replug; a real UART (no loopback / target was attached); logic inputs with real signals (the pins were idle); measurement-range switching (the device stayed in range 0) |

Nothing in the "not tested" row is claimed to work on hardware; it is covered by simulation and unit tests only.
**Driving a supply voltage on a real PPK2 was not tested** (source mode, voltage commands, DUT power switching): it would
power whatever is attached, so the voltage-program path is verified only against the simulator, a fake serial API and the
reader process. The command calls are the ones of `ppk2-api` (`set_source_voltage`, `toggle_DUT_power`); try it first with
nothing connected to the output pins. The same holds for the power supply's output, voltage and current limit.
The dashboard UI was exercised by automated tests, headless (offscreen) screenshots, and - for the browser view - a real
browser; it has not been reviewed on a physical display, on a high-DPI screen or with a screen reader.
[`tools/hw_validate.py`](tools/hw_validate.py) is the script to run when that hardware is available.

## Install

Python 3.11 or newer (developed on 3.13), Windows / Linux / macOS.

```bash
pip install -r requirements.txt        # numpy, pyserial, ppk2-api, PyQt6, pyqtgraph (pinned, see file)
python -m app                          # start the application
python -m app --simulate               # 2 simulated PPK2 + 2 simulated UART, connected - no hardware needed
```

Options: `--simulate`, `--open <recording-dir>`, `--no-restore` (ignore the saved layout), `--config-dir <dir>`,
`--headless` (no window, Qt `offscreen`) and the browser-view options `--web [PORT]`, `--web-host`, `--web-password`,
`--web-password-file`, `--web-view-only`, `--web-cert`, `--web-key`, `--web-fps`, `--web-quality`, `--web-size`
(see *Browser view*; `python -m app --help` lists everything). On Windows the application sets its own taskbar identity
and icon.

### One tab or one card only

A window that shows just what you ask for - no tab bar, and no device list unless `--sidebar`:

```bash
python -m app --list                                        # the tabs, card types and saved sources these options take
python -m app --tab scope --device "DPO4034"                # only the Oscilloscope tab, following (and connecting) that source
python -m app --panel eye --device "DPO4034" --set channel=CH1 --set bit_rate=1e6
python -m app --panel w_gauge --simulate --fullscreen
python -m app --tab "My layout"                             # a tab of the saved layout, by name
```

`--tab` takes a ready-made tab (`scope`, `sweep`, `widgets`, `battery`, `dashboard` ...) or the name of a tab in the saved layout; `--panel` a card
type (`scope`, `eye`, `power_chart`, `w_gauge` ...); `--set KEY=VALUE` (repeat it) gives the card its options (values are read as JSON, else as text -
the same names as the keywords of `ampersift.workspace.panel`); `--device NAME` is the source the card follows, and it is connected at start.

### Running a script without a window

```bash
python -m app --run script.py                    # no window; exit code 0 done, 1 the script raised, 2 usage, 124 timeout, 130 Ctrl+C
python -m app --simulate --timeout 600 --run check.py  one two      # demo sources, stop after 10 min, "one two" go to the script
python -m app --simulate --report result.xml --run check.py         # a CI report: JUnit XML (.xml) or JSON; exit code 3 when a test case failed
```

The script is the one of the Scripts tab (`import ampersift as ap`, [docs/SCRIPTING.md](docs/SCRIPTING.md)) and runs against the saved sources (or the
`--simulate` demo set, or another `--config-dir`); what it prints goes to stdout / stderr, the traceback of a failure to stderr. Options go *before*
`--run`: everything after the script is its own (`ap.args()`). Calls that need the window (`ampersift.workspace`) fail with a message saying so.
For a CI job the script records test cases (`ap.report.case("rail ok", 3.2 < v < 3.4, "rail out of range")`) and measured values (`ap.report.metric`);
`--report FILE` writes them when the run ends - **JUnit XML** for a `.xml` file (Jenkins, GitLab CI, GitHub Actions and Azure DevOps read it), JSON otherwise -
and the exit code is **3** when the script finished but a case did not pass. `ap.scopetest.sequence` records each step of a scope test as a case.

### Publishing to Prometheus and MQTT

```bash
python -m app --serve --simulate --metrics 9109                      # no window; http://127.0.0.1:9109/metrics for Prometheus to scrape
python -m app --serve --mqtt broker.lan --mqtt-topic lab/bench1 --mqtt-user rig --mqtt-password-file mqtt.pw
python -m app --metrics 9109 --metrics-host 0.0.0.0 --metrics-token-file token.txt     # the network needs a token
```

The newest value of every channel, the state of every source and counters (samples, lines, dropped readings, scope frames, capture-rule firings) go out as
Prometheus metrics (`ampersift_channel_value{source=...,channel=...,unit=...}`), and over MQTT as JSON under `<topic>/channel/<source>/<channel>`, with the
source states, every event as it happens, every finished capture and a retained `<topic>/status` (`online` / `offline` - a last will). The endpoint listens on
this computer only unless you give it a token; the broker password comes from a file or `AMPERSIFT_MQTT_PASSWORD`, `mqtts://` or `--mqtt-tls` uses TLS. Works in
a window, with `--serve` and with `--run`; from a script it is `ap.publish.prometheus()` / `ap.publish.mqtt()`
([docs/SCRIPTING.md](docs/SCRIPTING.md#publishing-appublish)). A Node-RED / Grafana setup is in [docs/INTEGRATION.md](docs/INTEGRATION.md).

### An unattended rig

```bash
python -m app --serve --metrics 9109 --mqtt broker.lan --record rig --record-every 24 --record-keep 14 --reconnect 30
```

`--serve` with `--record` records every source from the start in a **new recording every `--record-every` hours** and keeps only the newest `--record-keep` of the
recordings it made (nothing else is ever deleted); `--reconnect` connects a source again that failed and gave up. The sources, UART rules and capture rules are the saved ones,
so a restart - a reboot, a service restart - begins where the last run ended. From a script: `ap.unattended`. A systemd unit, Prometheus rules, a Node-RED flow and a Home
Assistant file are in [docs/INTEGRATION.md](docs/INTEGRATION.md) and `examples/integration/`.

### Controlling Ampersift from another program

```bash
python -m app --api                                  # the window, and a WebSocket API on 127.0.0.1:8766 (Tools > Remote control does the same)
python -m app --serve --simulate                     # no window: only the API, for a rig or a service
python -m app --serve --api-token-file token.txt --api-read-only
```

```python
from ampersift_client import connect                 # pip install clients/python on the other computer: no dependency but Python (NumPy when present)
ap = connect("ws://127.0.0.1:8766/", token="...")
scope = ap.scope("DPO4034"); scope.run(); print(scope.measure("CH1", ["freq"], frame=scope.wait_frame(timeout=5)))
```

It is the `ampersift` module over JSON-RPC 2.0 / WebSocket: every function is a method, devices / channels / eyes are handles, NumPy arrays and scope frames
travel compactly, `rpc.subscribe` pushes live values, scope frames and events, and `rpc.run_script` runs Python inside the application. Closed by default:
loopback only, a token, no web page of another site, optional read-only mode and TLS. Protocol, security and examples (also JavaScript):
[docs/CONTROL_API.md](docs/CONTROL_API.md).

### Portable Windows exe

```bash
pip install pyinstaller
python tools/build_exe.py            # -> dist/Ampersift.exe   (one file, ~57 MB, nothing to install on the target PC)
python tools/build_exe.py --venv     # same, but built in a fresh virtual environment (cleanest; needs internet)
python tools/build_exe.py --console  # keep a console window (to watch a --headless --web server's output)
```

The exe contains Python, Qt, numpy and the application; the PPK2 uses Windows' built-in USB serial driver. It unpacks itself
to a temporary folder when it starts (a few seconds the first time). It takes the same command line as `python -m app`
(`Ampersift.exe --headless --web 8765 --web-host 0.0.0.0 ...`); started from a terminal it prints there, and
`Ampersift.exe --selftest` checks the packaged program (imports, Qt, JPEG, the PPK2 reader process). Settings stay in
`%APPDATA%\ippk`; give `--config-dir <folder>` (e.g. next to the exe on a USB stick) to keep everything in one place.
The exe is not code-signed, so Windows SmartScreen or an antivirus may warn about it on first run. The build was verified by
running the exe headless with the browser view (login, live frame, simulated devices); it was **not** run against a real
PPK2 from inside the exe.

**Licence:** GPL-3.0-or-later, see [LICENSE](LICENSE): you may use and change it, but any distributed version must be shared under the same licence, with its source.

**Binding note:** PyQt6 is GPL-3 / commercial. This project's own code makes no assumption about the binding; to ship
under another licence replace PyQt6 with PySide6 (LGPL) - the imports are `from PyQt6 import …` in `app/ui/` only.

## Quick start

**Getting started** (*Help ▸ Getting started*) is a checklist that opens by itself the first time the application starts with no sources and ticks itself off as you go: add a
source (or the simulated demo set), connect it, watch it deliver, mark a moment, record a run, try a script - each step has a button that does it. Tick *Do not open this by
itself again* to switch it off; `ampersift.workspace.getting_started()` reads it from a script.

1. **Sidebar → *Devices* ▸ `Add ▾ ▸ Detect PPK2 devices…`**. A PPK2 exposes two serial interfaces with the same USB serial
   number; the one recognised by `ppk2-api` is ticked by default. Open **Settings…** for mode (ampere / source),
   source voltage, spike filter, stall timeout, auto-reconnect. Add UARTs under *Logs* ▸ `Add ▾ ▸ Detect UART ports…` (lists the serial ports - nothing is opened - and adds the ticked
   ones at the baud rate you choose) or `Add ▾ ▸ UART (enter the port)…` to enter everything by hand (port, baud, data bits, parity,
   stop bits, flow control, encoding, line ending, partial-line flush).
2. **Connect all** (`Ctrl+Shift+C`) - or connect/disconnect/reconnect any single source from its sidebar card (`⋮`).
   Cards show state and live current; the *Device Control* card shows the state and measured rate; its *Info* tab lists
   exactly counted drops (and `+~n` estimated), reconnects and the last error.
3. Use the default *Main Analysis* tab, open another one from the **Tabs** menu (ready-made tabs, a tab per device,
   new / rename / duplicate / close), or `View ▸ Layout preset` / `Add panel`.
4. **Record ●** (`Ctrl+R`) writes everything to the recordings folder; pause/resume or stop at any time.
   `File ▸ Open recording…` replays it with no hardware.

The PPK2 samples at a fixed **100 kSa/s** (set by the device, not configurable); everything else - mode, voltage,
filter - is per device.

## The dashboard

* **Sidebar**: three sections with the same header (icon, name, **Add** button): *Devices* (PPK2s), *Logs* (UARTs) and, below
  a thin draggable divider (its position is remembered), *Automation*. *Add* under Devices and Logs offers *Detect…*,
  *enter the port* and *Simulated…*; under Automation it opens the new-button dialog.
  Tabs are in the **Tabs** menu (switch, open a ready-made tab, device tabs, new / rename / duplicate / close).
* **Automation buttons**: press **Add** under *Automation* to define a button - **caption**, **colour**, **shell**
  (bash / PowerShell / cmd.exe) and a multi-line **command**, optional working folder, "ask before running", "show
  output". A click runs the command in the background (the UI never waits); the button shows running / ✓ / ✗, clicking a
  running button stops it, a failing command opens its output window, right-click = edit, duplicate, reorder, delete,
  show output. Commands see `IPPK_RECORDINGS_DIR`, `IPPK_RECORDING_PATH`, `IPPK_SELECTION_START_S`,
  `IPPK_SELECTION_END_S`, `IPPK_DEVICES`. bash means Git Bash when Git for Windows is installed (the WSL launcher is only
  a last resort). They are stored in `settings.json` (`automations`); nothing ever runs by itself, and the commands are
  yours - the application does not check or sandbox them.
* **Dialogs** have no operating-system title bar either: they get the same dark title bar (app icon, title, close), can be
  moved by it, and resizable ones resize from their border. File dialogs are Qt's (themed, not the native Windows ones) so
  everything looks the same; colours are chosen with swatches (see *Fonts*).
* **Detecting ports**: *Add ▸ Detect…* (PPK2 or UART) opens a table - tick, port, device, USB id, serial number, baud rate and a
  name you can edit - with a filter, "show Bluetooth / virtual ports", select all / none, Refresh and a helpful empty
  state. Ports are only listed, never opened.
* **Automation buttons can be resized and rearranged**: drag a button's right or bottom edge to change its width or height
  (double-click the right edge for automatic width; right-click ▸ Size ▸ half / full width), and drag a button onto another
  place to reorder it - a marker shows where it will land.
* **Sweep card - a clean view**: the card shows what the device has now (with "actual …" beside it for a device that reads back), the
  **chart** (the staircase, a playhead while it runs, a dashed line for what the device really has, a thin progress strip), one
  **Run / Pause / Resume** button (a small ■ appears while a program runs) and a **Config** button with a one-line status. What is swept is
  chosen in the card's menu ▸ *Device* (a supply's voltage or current limit, an Arc, a PPK2, an attenuator channel or all channels, a chamber).
  Everything else lives in the Config **modal**: device and mode, the program
  as text, the table of steps, repeat / end action / start-at-step, saved programs, the chart's time axis and a Run
  button. The modal and the chart are two views of one program that stay in step - a text line (`2V 200min, 3V 10min, 1V 10s,
  ramp 4.5V 30s, repeat 3, then off`; voltages `3V`, `2.5 V`, `3300mV`; durations `250ms`, `10s`, `5min`, `1h30m`;
  separators `,` `;` `->` `then` `and`), a table (voltage, duration, ramp, note; add / duplicate / delete / reorder) and the
  chart itself (voltages `3V`, `2.5 V`, `3300mV` - currents `0.5A`, `250 mA` - attenuation `12.5 dB` - temperatures `85C`, `-20 °C`; a chamber
  program adds `settle 1C` and `settle timeout 30min`, see [docs/SWEEP.md](docs/SWEEP.md)). On the chart drag a step's **top edge** to change its value
  (50 mV snap for a voltage; 0.5 dB / 0.5 °C for the others), drag its **right edge** to change its
  duration (round values; Shift = free), double-click empty space to add a step, right-click for more. Because 10 s and
  200 min cannot share a linear axis the graph is *compressed* (width grows with the logarithm of the duration) by default;
  *equal width* and *true time* are one click away. **Run / Pause / Stop**, "start at step N", repeat count or forever, and
  an end action (keep, return to the first voltage, switch the DUT off). The program is timed by its own thread (a busy UI
  cannot make a step late); the card asks before the first run on a device, refuses when the device is not connected or
  is in Ampere Meter mode (with a "Switch to Source mode" button), locks its editors while running and shows a playhead,
  elapsed / remaining time and the live output voltage. Programs can be saved by name, imported / exported as JSON, or
  started from built-in examples (battery discharge, brown-out sweep, wake-up ladder, hold-and-dip; fade-outs for an attenuator;
  cold-hot cycles for a chamber). A ready-made *Sweep* tab combines it with the current chart. Layouts saved as *Voltage Control* open as *Sweep*. Voltage steps are stored as events in recordings, and
  **energy over any window is integrated piece by piece** with the voltage each part had.
* **Device Control** shows the settings of the *selected kind*: a PPK2 page (mode, start voltage, sample rate, display
  down-sampling) or a UART page (port, baud, data bits, parity, stop bits, flow control, encoding, line
  ending, partial-line flush, line / byte counters). The two kinds have different pages.
* **Fonts**: logs and code use a softer monospace (Cascadia Mono, then JetBrains Mono / Cascadia Code / Consolas ...).
  Automation buttons have a selectable **text colour** (or automatic black / white for contrast). Colours are chosen with
  swatches or a `#rrggbb` field (Qt's colour-picker dialog is not used).
* **Window**: no operating-system title bar (on Windows 11 the window has rounded corners and a thin border) - drag the header to move the window, double-click it to maximize,
  drag the border to resize; minimize / maximize / close are right of the clock. Cards are separated by equal 6 px gaps
  and each card (title bar and body) is one surface colour.
* **Modes** (header): *Live* (acquiring and displaying), *Paused* (monitoring: displays freeze, acquisition and
  recording continue), *Recorded: …* (a saved session; no hardware). The three are never mixed: live charts freeze when
  paused, recorded data is read from disk.
* **Cards**: drag a title bar to move/dock/float a card, drag the separators to resize, **▁ minimize** (the card goes to
  the tray at the bottom of the tab and comes back with one click), **▢ maximize** (or double-click the title bar; the
  rest of the layout is restored exactly), **⧉ copy image**, `⋯` rename / duplicate / float / close. Small cards never
  crop their content: forms scroll, long names are elided with a tooltip.
* **Layout / Sync / Time range** (tab toolbar): *Side by side*, *Stacked*, *Independent*; the sync switch; follow
  window (10 s … 1 h, full range); *go to time*; play/pause; reset view.
* **One card per device**: `Devices` tab - a chart, statistics and control card for every PPK2 and a log card for every
  UART. Cards created this way are *pinned* (the sidebar selection does not move them).
* **Hover and selection are synchronised** across every card of a sync group - current charts, comparison, histogram,
  logic lanes and UART log: hovering draws the cursor (with timestamp and per-device values on charts) everywhere,
  hovering a log row marks its instant on the charts, and a window selected on *any* of them (Shift+drag) appears on all
  of them and feeds Statistics / Time Selection. Leaving a card hides the shared cursor; `Esc` clears the selection.
* **Statistics of a selected window on every chart**: Shift+drag on the current, instrument, logic and histogram charts, on the line, step,
  scatter, area and strip plots, and on a Script Plot selects a window and a quiet line under the chart gives, per trace, its minimum, mean,
  maximum, standard deviation and peak to peak (the current chart adds the charge, the logic chart how long an input was high and how often it
  changed). *Selection ▸ Statistics of the selection* in the card menu switches it off.
* **Device Statistics and Time Selection work with instruments too**: their *Device* menu lists the multimeters and supplies as well as
  the PPK2 / Arc, and the cards read the window selected (or shown) on that instrument's chart - average, min, max and standard deviation of
  one channel (*Channel* in the card menu; a current channel also gets its charge). Sleep / active states stay a PPK2 feature.
* **Moving a card to another tab**: drag the card by its title bar and let go over another tab's header (or over a standalone tab's window) - the tab is framed while the
  pointer is over it - or use the card's ⋮ menu ▸ *Move to tab*, which lists the other tabs (the ones that are windows too) and *New tab*. It is the card itself that moves -
  its settings, its data and any unsaved script go with it - and it lands next to the last card of the other tab.
* **Standalone tabs**: right-click a tab ▸ *Standalone* takes it out of the tab bar into a window of its own - the same cards, in a window with
  the application's own header. Closing that window puts the tab back (so does *Dock back* in its header menu); a right click on its header renames it or closes
  the tab. Standalone windows are saved with the layout (place and size) and come back at the next start.
* **Hide to the system tray**: the button left of minimize / maximize / close in the window header hides the main window to an
  icon in the system tray while the acquisition, the recording and the scripts keep running (standalone tab windows stay where they are); a click on the
  icon brings the window back, its menu has *Show* and *Quit*. Docking a standalone tab back while the main window is in the tray brings the window back too.
* **Every setting is in the card's ⋮ menu**: whatever a card's toolbar offers (Follow live, Window, Time axis, Log, Auto-Y, Fit, export ...) is
  also an entry of the menu, so the toolbar can stay hidden.
* **Annotating a chart** (the pen button in its title bar, or `T` text · `A` arrow · `R` ruler): text notes, arrows and
  rulers that report Δt and ΔI. They are stored as annotation events (saved with the recording, listed in *Events*),
  anchored to time and current - not to pixels - so they follow zoom, pan and log axis. Right-click an annotation to
  edit, recolour or delete it.
* **Which device a card shows** is chosen in the card's `⋮` menu, not inside the card: *Device* (Device Control, Statistics,
  Time Selection, Sweep, Histogram), *Devices shown* (charts), *Sources* (UART log) and *Lanes* (logic).
* **Devices and line style of a chart**: the card's `⋮` menu has *Devices shown* (tick the devices this chart displays -
  for example one PPK2 in the top chart and another in the second) and *Line colour and style*. The coloured square in the
  legend (top right) does the same: click it to choose that trace's colour, line width, line style (solid, dashed, dotted,
  dash-dot) and whether the min / max envelope is drawn; *Device colour* restores the default. The choices are stored with
  the layout, per chart.
* **Annotated selection**: select a window (Shift+drag), right-click ▸ *Annotate selection…* and enter a note and a colour
  (swatches or `#rrggbb`; the last colour is remembered). The span is shaded in that colour and its name stays at the top of
  the plot while you zoom. Right-click the span to edit its text and colour, pick another colour or delete it.
* **Images**: the copy button (or `Ctrl+Alt+C`) puts the card as an image on the clipboard; `Ctrl+Alt+S` saves a PNG.
  Charts export at 2× with annotations, legend and a caption (title and time range).

## Bench instruments

These instruments can be added next to the PPK2s:

| Instrument | Kind | Connection |
|---|---|---|
| OWON XDM1041 digital multimeter | multimeter | USB serial (115200 8N1) |
| Keithley DMM6500 multimeter | multimeter | LAN (raw socket, port 5025) or VISA / USB (`pip install pyvisa pyvisa-py`); the meter must use its SCPI command set |
| OWON SPE6053 power supply (0-60 V, 0-5 A) | power supply | USB serial (115200 8N1) |
| Korad KD3005P power supply (0-30 V, 0-5 A) | power supply | USB serial (9600 baud) |
| East Tester ETP3005A power supply (0-30 V, 0-5 A); ETP1503A, 1506A, 3003A, 3010A, 6003A, 6005A use the same protocol | power supply, **no output switch** | RS-232 (DB9, 9600 8N1; use a USB-RS232 adapter) |
| Mini-Circuits RC4DAT / RC8DAT RF attenuators: RC4DAT-6G-30 / -6G-60 / -6G-95 / -8G-95 / -8G-120H (4 channels) and RC8DAT-8G-95 (8 channels), 0-30 ... 0-120 dB in 0.25 dB (0.05 dB) steps | attenuator | Ethernet (HTTP to its IP address) |
| Vötsch VT 4002 climate chamber (-40 to 180 °C setpoint range, changeable) | climate chamber | RS-232 serial (9600 8N1, chamber address 00) |

* **Adding**: *Devices ▸ Add ▸* the kind of instrument (one entry each: multimeter, power supply, RF attenuator, climate chamber, oscilloscope, LuxProbe camera) opens the settings dialog, where the
  *Model* box chooses the model (OWON or Keithley, OWON / Korad / East Tester ...): name, colour, the connection (COM port - `Detect` lists the
  ports and nothing is opened until the device is connected -, IP address, VISA resource), and for a multimeter its function, range
  and speed. *Simulated multimeter…* / *Simulated power supply…* / *Simulated RF attenuator…* add instruments that answer like the real
  ones, to try everything without hardware. Instruments are connected, disconnected, reconnected, renamed and removed like any other device.
* **RF attenuator**: choose the *Model* in its settings (it decides the 4 or 8 channels that are recorded and the range). Its card
  is the **Attenuator Control** panel (the attenuator's device tab and the *Instruments* tab use it; it has no Settings / Info tabs and no
  status row) with the model as title, gear / refresh / connect icon buttons and one
  **card per channel**: its number in the channel's colour, a lock switch (a channel that is off cannot be changed by accident), the attenuation in
  big digits you can type into or step with the arrows, the mouse wheel or Up / Down (Shift = 1 dB, Ctrl = 10 dB), and a slider from 0 dB to the
  model's maximum. A change is sent a fifth of a second after the last edit and the card then shows the value the attenuator took (it
  rounds to its step); there is no Apply button - the slider, the arrows and typing apply by themselves. A Sweep sets one channel or all of
  them over time. Nothing is powered by it, so
  there is no confirmation. The attenuation each channel reports is recorded once a second and every change made here is an event on the
  charts. Set its IP address with Mini-Circuits' own software first; the protocol and the models are in
  [docs/protocols/minicircuits-rc4dat.md](docs/protocols/minicircuits-rc4dat.md).
* **Multimeter**: the *Device Control* card shows the live reading in large type and sets function (DC / AC voltage and current,
  resistance, 4-wire resistance, frequency, period, capacitance, temperature, diode, continuity), range and speed; the instrument's own
  front-panel choice is followed. Readings are timestamped on the session clock, an overload reads *overload* (a gap in the trace) and
  a change of function changes the unit of the trace from that moment (older readings keep theirs).
* **Power supply**: *Device Control* sets the **voltage** and **current limit** (each applied with *Set* or Enter) and has an **Output**
  button - switching the output ON asks for confirmation the first time per device in a session. Connecting only reads the supply:
  it never changes its output, voltage or current limit. Measured V, I and P are recorded with the voltage setpoint.
  The **East Tester ETP supplies have no output switch** (their output is live whenever the supply is powered; the manufacturer's protocol has
  no command for it): the Output button is shown as *Output: always on*, there is no output confirmation, and the Sweep's end action
  *switch the output off* is not offered for them. Their reply formats are not documented; unusual replies are refused with the raw text
  quoted instead of being recorded as numbers (see [docs/protocols/east-tester-etp3005a.md](docs/protocols/east-tester-etp3005a.md)).
  The *Sweep* can run its staircase programs on the supply's voltage (0-60 V) or current limit; the end action "switch the output off" turns
  the output off; a program never switches the output on by itself - it says so when the output is off.
* **Chart card**: *Instrument Chart* draws one plot per channel (a multimeter: one; a supply: V and I, optionally P and the setpoint)
  on the shared time axis with the shared cursor, selection, zoom and live window; each plot has the latest (or cursor) value in
  large type and the min / mean / max of the selection or view. A device tab (device card ⋮ ▸ *Open dedicated cards*) and *Tabs ▸ Open
  tab ▸ Instruments* arrange the chart with the control card. The card menu chooses the device and channels and exports CSV.
* **Recording**: readings are written to `series/<id>.bin` (see [docs/RECORDING_FORMAT.md](docs/RECORDING_FORMAT.md)) and come back
  when a recording is opened; supply output switches and programmed voltage steps are events on the charts.
* **Protocol and testing**: the XDM1041's commands follow OWON's XDM1041 / XDM2041 programming manual, the SPE6053's are the set
  reported working on the same-family SPE6103, the Korad's the KA-series syntax, the DMM6500's the SCPI subsystem of its reference
  manual and the RC4DAT's the Mini-Circuits programming manual. **None of them was tested on the real instruments here** - run
  `python tools/hw_instruments.py --meter COMx --psu COMy --korad COMz --etp COMe --dmm6500 HOST_OR_VISA --attenuator HOST --chamber COMc` (any
  subset) to check yours. It only reads; `--output-test` switches a supply output on at 1 V / 0.1 A for a few seconds (use it with
  nothing connected to the terminals), `--att-test` sets attenuator channel 4 to 20 dB and back, `--show-frames` prints the chamber's
  raw frames and `--chamber-test` writes its setpoint once (it does not start or stop it). The commands of every device are described in
  [docs/protocols](docs/protocols/README.md).

## Climate chamber

The **Vötsch VT 4002** is read and controlled over its RS-232 ASCII protocol (add it with *Devices ▸ Add ▸ Climate chamber (Vötsch
VT 4002)…*; COM port, chamber address, temperature limits; *Simulated climate chamber…* behaves like a chamber with a thermal model).
Its actual temperature and setpoint are recorded as `T` and `Tset` (°C) and drawn together in the *Instrument Chart*.

* **Device Control**: the live temperature, a **setpoint** (applied with *Set* or Enter, limited to the configured range), **Start
  chamber** / **Stop chamber** (the first start per device and session asks for confirmation) and, while the chamber reports an alarm, its
  error text with a **Quit error** button (asks first). **Connecting only reads**: it never starts the chamber or changes its setpoint, and
  a setpoint change leaves the start state as it is.
* **Temperature Chamber Control** (*Tabs ▸ Open tab ▸ Temperature Chamber Control*, or the chamber card's device tab): program the chamber like the Sweep programs a
  supply - steps and ramps in text (`85C 2h, ramp to -20C over 45min, 25C 30min, settle 1C, repeat 3, then stop`), a table and a graph with
  the live actual temperature drawn over the program. A step can wait until the chamber is within a tolerance before its hold time starts
  (with a maximum wait). Before a run it asks, names the device, its limits and the end action, and - when the chamber is stopped -
  offers *Start chamber and run*, *Run program only* or Cancel; a program never starts the chamber by itself and only the end action
  *stop chamber* ever switches it off.
* **Protocol and testing**: from the manual's "ASCII protocol" appendix and the community drivers pyVT4002 and VTSimple (see
  [docs/protocols/votsch-vt4002.md](docs/protocols/votsch-vt4002.md)). **Not tested on a real chamber**: the reply layout differs between
  chamber configurations, so replies are parsed generically and a write that is not acknowledged ends in a clear error. Run
  `python tools/hw_instruments.py --chamber COMx --show-frames` first - it only reads.

## Oscilloscope

The **Tektronix DPO4034** (350 MHz, four channels, 2.5 GSa/s, records up to 10 M points) is controlled through **PyVISA**: choose it in
the same dialog (*VISA resource*, *Timeout*; *Detect…* lists what VISA sees), `pip install pyvisa pyvisa-py` (or install NI-VISA) and connect it by
USB or Ethernet. Everything the card shows is live from the scope: four channels (on / off, scale, position, coupling, bandwidth limit, probe
ratio), timebase, record length, acquisition mode (sample, peak detect, hi-res, average with 2 ... 512 acquisitions, envelope), edge / rise-time /
pulse-width triggers with source, level, slope, holdoff and Auto / Normal / Single, Run / Stop / Force / Autoset, waveform transfer in binary
with the scope's own scaling, and measurements made by the scope (*Measurements ▸ By the scope*). The scope rounds what it is told and the
card follows what it really has. *Not tested on a real scope*: the driver follows the DPO4000 programmer manual and was verified against
a simulated instrument; start with `python tools/hw_tek.py --list`. Details, the command table and the limits:
[docs/protocols/tektronix-dpo4034.md](docs/protocols/tektronix-dpo4034.md).

The **OWON VDS1022** (40 V input) and **VDS1022I** (isolated, 400 V input) USB oscilloscopes are driven **natively over USB** by the
application (*Connection ▸ Native USB*, the default) or, as an alternative, through the `vds1022` Python package by florentbr (an optional
dependency you install yourself; this project neither copies nor bundles it). Add one with *Devices ▸ Add ▸
Oscilloscope (OWON, Hantek, Tektronix DPO4034)…* (name, colour, model, connection, firmware file or folder, frames per second, recording options);
*Simulated oscilloscope…* adds a simulated scope (a 1 kHz square wave on CH1 and a sine on CH2) that answers every setting, to try
everything without hardware.

**What you need for a real scope**

* **native USB (default)**: the **WinUSB driver** bound to USB `5345:1234` (Zadig; it replaces OWON's libusb0 driver) and nothing else;
  only one program can use the scope at a time. *Not tried on a real scope*: `python tools/hw_owon.py --list`, then `--raw`, shows what it
  reads (see [docs/protocols/owon-vds1022.md](docs/protocols/owon-vds1022.md) for what is inferred rather than known);
* *or* the package link: `pip install "git+https://github.com/florentbr/OWON-VDS1022.git#subdirectory=api/python"` (it needs `pyusb`,
  `numpy`, `pandas`, `bokeh`), a libusb-compatible driver (OWON's own, or WinUSB through Zadig), and only one real scope per process;
* **OWON's FPGA firmware**: it is uploaded at every power-up and **comes with the application** (`app/assets/firmware/owon`, the five
  `VDS1022_FPGAV<n>_*.bin` images; the scope's hardware version picks one). The *FPGA firmware* field starts with that folder; choose another
  file or folder if you have a different set. See the `NOTICE.txt` next to the files for where they come from.

**Hantek 6022BE / 6022BL (native)**: choose the model in the same dialog; nothing to `pip install`. What you need:

* **its firmware** (the chip has none of its own and the application loads it at every power-up): sigrok's `fx2lafw-hantek-6022be.fw` /
  `fx2lafw-hantek-6022bl.fw` **come with the application** (`app/assets/firmware/hantek`, GPL, see `NOTICE.txt` and `COPYING`) and are the
  default of the *Firmware* field; choose another file or folder (an OpenHantek6022 `.hex`, for example) and say which *Firmware family* it
  is (or leave *Detect from the file name*);
* **the WinUSB driver** (Zadig) for the scope with and without firmware (`04B4:6022` / `04B4:602A`, then `04B5:...` or `1D50:608E`);
  only one program can use the scope at a time.

The Hantek has what its hardware has: DC coupling, edge trigger on CH1 / CH2 (done in software), sample rates from 10 Sa/s to 16 MSa/s, no
MULTI port, no peak detect, ranges 20 mV/div ... 1 V/div (x1 probe); the controls offer only those, and the volts are computed from the
nominal zero and gain (*Measure zero offset…* with the inputs shorted improves the zero; expect a few percent of gain error).
Details, the protocol and the limits: [docs/protocols/hantek-6022.md](docs/protocols/hantek-6022.md).

**The panel** (*Tabs ▸ Open tab ▸ Oscilloscope*, or *Open Oscilloscope* in the scope card's menu) follows a bench scope's layout:

* **Top bar**: *Run*, *Stop*, *Single*, *Force*, *Autoset*, the timebase (s/div), the sample rate, the memory depth and a status pill
  (Trig'd / Auto / Wait / Stop / Roll) with the frame rate.
* **Display**: a 10 x 10 division graticule (a channel's full range is 10 divisions), CH1 yellow, CH2 cyan, Math magenta; draggable channel
  offset, trigger level and trigger position markers; vertical (X1 / X2) and horizontal (Y1 / Y2) cursors; mouse wheel changes the timebase
  (Ctrl: the selected channel's scale); persistence and averaging; roll mode for slow timebases; an FFT plot (rectangular, Hann, Hamming,
  Blackman; dBV or Vrms) with its peak list.
* **Settings** (right): *Channel* (on/off, coupling AC / DC / GND, probe x1 ... x100, scale, offset, invert, label), *Trigger* (edge / slope /
  pulse, source CH1 / CH2 / EXT, condition, level(s), width, holdoff, position, auto / normal / single sweep), *Acquisition* (timebase,
  roll, peak detect, MULTI port, calibrate, flash backup), *Math* (CH1 +, -, x, / CH2, FFT).
* **Bottom tabs**: *Measurements* (frequency, period, peak-to-peak, amplitude, max, min, top, base, mean, RMS, AC RMS, duty cycles, widths,
  rise and fall time, overshoot, preshoot, CH1-CH2 phase and delay; whole frame or between the cursors), *Cursors*, *Channels*, *Decode*
  (UART and I2C with the packets listed and drawn on the trace).
* Keys: Space run / stop, S single, F force, A autoset, arrows move the active cursor or marker.

**Eye diagram**: the *Eye Diagram* card (*Add panel ▸ Instruments and control*) follows a scope, folds the frames of the channel that carries a
digital signal on the bit time and draws the density in colour (1 to 3 unit intervals wide - 2 UI is half an eye, a whole eye and half an eye, as on a scope -
persistence, linear / square-root / log intensity; a square wave shows both of its phases crossing in an X, as the eye of data does - give its own frequency as the bit rate to fold it on its whole period),
and nothing else on the card, drawn on the same graticule as the Oscilloscope card (dark screen, division lines, brighter centre axes with ticks, volt labels) - the options (scope, channel, bit rate, unit intervals, persistence, intensity, mask, Clear, Freeze) are in the card's **⋮** menu and the
persistence is shown in the corner of the plot; the measurements (bit rate, eye height and width, jitter, SNR, crossing level) are read with `workspace.eye_metrics` /
`eye.metrics()` rather than written under the plot. *Bit rate ▸ Automatic* finds the rate from the edges; the clock
is recovered from every frame, so a rate a few percent off or a drifting transmitter still gives a still eye. It wants a two-level signal and a
timebase that shows many bit times (20 or more) in Sample mode. The *Mask* menu adds an **eye mask test**: a hexagon, diamond or rectangle (size 50 to
150 %) is drawn over the eye - green while the eye keeps out of it, red when it does not - and a line under the plot gives the verdict, the share of samples
inside and the *margin* (how many percent the mask could grow before the eye touches it); beyond the mask, levels over 130 % or under -30 % of the
swing count as overshoot. Analysis: `app/analysis/eye.py`, `app/analysis/eye_mask.py`; scripts: `ampersift.eye`, `scope.eye(n)`, `eye.mask_test(...)`
(presets or polygons of your own), `ampersift.workspace.eye` ([docs/SCRIPTING.md](docs/SCRIPTING.md#eye-diagrams)).

**Capture on event** (*Tools ▸ Capture on event…*): rules that capture a scope when something happens, with no script running. A rule can also read the
scope's own frames with its decoder - a UART text or an I2C transaction (`NACK`, an address, a byte) - and then the frame that held the message is the one
saved, with no waiting. A rule watches a
channel (a PPK2's current, a multimeter reading, a UART field, a number a script publishes) leaving a window `below .. above` for a given time, or an
event on the timeline (typically a UART line that matched a UART event rule). It then takes 1 to 50 frames of a scope - the next ones, a single
trigger of the scope itself, or a forced trigger - saves each as CSV (`captures` next to the recordings, or a folder you choose) and puts a marker on
the timeline at the moment it saw the event, carrying the file names. A rule fires once per excursion, holds off for a few seconds afterwards, can stop
after N captures, and never connects a scope by itself; the table shows how often each fired and the history shows each capture and its files or its
error. The capture starts when the application sees the event (about 50 ms), so it records what follows it - for the signal before it use the scope's
trigger. Rules are saved with the settings; scripts: `ampersift.captures` ([docs/SCRIPTING.md](docs/SCRIPTING.md#capture-on-event-apcaptures)).
*Verified against simulated scopes only.*

**Scope Limit Test** (*Add panel ▸ Instruments and control*): a go / no-go test of a signal. Every frame of the scope is measured and checked
against limits you give - a frequency window, a minimum peak-to-peak, a maximum RMS ... any of the 21 measurements of the Oscilloscope card on any channel,
with a lower and / or an upper bound. A big **PASS / FAIL** shows the newest frame, the counts say how many frames passed, and per limit the table gives
the value now, the mean and spread, the worst margin to a bound and how often it failed (a measurement that does not apply - no edges - fails with its
reason). The *Mask* menu adds a **waveform mask**: the waveform must stay inside a band around a golden waveform - made from the average of the last
frames with a tolerance in volts, in time (the waveform may be early or late), as a share of its size and as a number of standard deviations of its own noise,
or loaded from a file saved earlier - and every frame is tested against it as well (its row shows the samples outside and the nearest approach to the band).
*Pause* freezes it, *Reset* starts the run again, *Export CSV* saves the table; the limits and the mask are saved with the layout. For scripts and
production tests: `ampersift.scopetest` - `check` (the same test on a few frames, with the verdict), `make_mask` / `mask_check` / `save_mask` / `load_mask`
(the waveform mask: golden waveform, limit curves, a band, keep-out areas), `sequence` (a whole test: steps that change things, capture and check, a verdict and an
**HTML report** - one file with the verdict, every step's limits and statistics and the waveforms with their mask), `stats` (mean, spread and extremes over frames),
`sweep` (step the timebase, a range, the trigger level ... and measure at each step, restoring the scope afterwards) and `log` (a CSV of a
measurement every so often) ([docs/SCRIPTING.md](docs/SCRIPTING.md#scope-automation-apscopetest)).

**Safety**: per the package's documentation the scope measures 40 V peak-to-peak with a x1 probe and 400 V with a x10 probe, and the maximum
input voltage is 40 V for the VDS1022 and 400 V for the isolated VDS1022I; mains cannot be measured with a x10 probe, and the channels share
one ground. *Calibrate* asks you to disconnect the probes first. The application only **reads** the scope's flash (*Save flash backup…*); it never writes it.

**Recording**: frames are recorded with the session (about 5 per second by default) and roll data continuously; see
[docs/RECORDING_FORMAT.md](docs/RECORDING_FORMAT.md). **Protocol and testing**: [docs/protocols/owon-vds1022.md](docs/protocols/owon-vds1022.md).
**Not tested on a real scope**: the OWON driver was verified against a simulated scope and a stand-in for the package only; run
`python tools/hw_scope.py --firmware <file>` first (it only reads). The Hantek driver was written from the public sigrok and OpenHantek6022
protocol sources and verified against a simulated chip (and its USB layer on a real WinUSB device), never on a real 6022: begin with
`python tools/hw_hantek.py --list` (it only looks), then `--model ... --firmware ...` with a known signal.

## Qoitech Otii Arc / Arc Pro

The Otii Arc and Arc Pro (same software interface) are power sources like the PPK2: their main current is recorded as a sample
train (default 4000 Sa/s, in µA), so the current chart, histogram, statistics, analysis, recording and replay work as for a PPK2 (the
Arc has no logic inputs). A source can be driven in four ways, chosen by its **Connection** setting:

* **Through the Otii application (TCP)** - the default. The Arc is driven by the **Otii desktop application**: it must run on the
  computer, logged in, with an **Automation Toolbox licence** reserved and its TCP server enabled (default `127.0.0.1:1905`), the Arc
  connected, and the Python client installed: `pip install otii-tcp-client` (Python 3.10 or newer). Without the package or a reachable
  Otii the source reports what is missing. Otii cannot stream to a script in real time: a recording is started inside the Otii project
  and the new samples are polled about five times per second, so samples arrive in bursts, their time on the session clock is only as
  accurate as that polling plus Otii's own latency (do not expect sub-100 ms alignment with other sources), and **every connection
  leaves a recording in the Otii project**.
* **Native - Otii Arc serial (direct USB)** - drives an **Otii 2**-generation Arc directly on its own USB serial (COM) port, with no
  Otii application and no licence. Needs firmware 1.1.x (hardware 1.0-1.3) and `pyserial` (already a dependency for the PPK2 / UART
  paths). The Arc's `d:` stream carries four samples per 1000 Hz line, so this path delivers a real **4 kSa/s** sample train (the Sample
  rate setting is ignored here).
* **Native - Otii 3 core (`otii_core.exe`)** - drives an **Otii 3**-generation Arc / Ace through Qoitech's own headless
  `otii_core.exe` (part of every Otii 3 installation, under `resources\otii_core.exe`), again without the desktop application or a
  licence. A real *samples* data view is bound on the recording and a `viewport fixed` window is kept moving over it (a 200 ms span
  requested every 10 ms, so the feed runs at ~90 updates/s and is not tied to the outline's coarse ~100 ms end updates), so the core
  pushes the full-rate `samples_view_binary` sample train (each window contains every sample of its range); `size` in those frames is a byte count.
  The executable is found via the source's *otii_core.exe* field, the `OTII_CORE_EXE` environment variable, or the usual install
  locations.
* **Native - detect automatically** - uses the serial port when an Arc is present and `otii_core.exe` otherwise.

The two native paths use the vendored drivers in `app/devices/otii_native/` (the Otii 2 serial protocol and the Otii 3 console client)
through the adapter `app/devices/otii_direct.py`. Otii 3's own USB link is an unpublished binary packet transport, which is why the
core - not a direct driver - is the Otii 3 native path.

Both native paths can also capture the **target's own UART log** - the serial output of the firmware under test - into the shared
**UART Logs** panel, time-aligned with the current trace: tick *Capture the target's UART log* in the source's settings and set the baud
rate (115200 by default; the Arc's own default is 230400). On the Otii 3 core the Arc exposes it as a companion `Uart` device whose `rx`
channel is a **log** measurement, read with `logview` / `log_view`; on the Otii 2 serial path it is the `rx` stream enabled with
`uart`/`uartbaud`/`setch rx`. The application (TCP) path cannot read its UART log - the Otii automation API only exposes a legacy `rx` shim -
so the option is offered for the native connections only. The Otii 2 received-data framing is **not documented** and the Otii 3 log has not
yet seen real traffic: both are best-effort and **unverified against hardware** (see
[docs/protocols/qoitech-otii3-core.md](docs/protocols/qoitech-otii3-core.md) and
[docs/protocols/qoitech-otii-arc-serial.md](docs/protocols/qoitech-otii-arc-serial.md)).

* **Adding**: *Devices ▸ Add ▸ Otii Arc / Arc Pro…* (the connection mode, the Otii host and port or the serial port / core path, the Arc
  name filter, output voltage 0.5-5 V, maximum current, sample rate, range, the UART log capture and its baud rate, and two options that
  default to *off*: switch the output on when connecting / off when disconnecting). *Simulated Otii Arc…* adds a simulated one that answers
  like the client does, to try everything without hardware.
* **Control**: *Device Control* sets the output voltage, the maximum current and the range, and has an **Output** button (switching ON asks
  for confirmation the first time per device in a session); Sweep programs can drive the Arc (0.5-5 V). Connecting never switches
  the output on unless you ticked that option.
* **Testing**: all three transports were verified against stand-ins (a simulated Otii, a fake serial Arc and a fake `otii_core.exe`); the
  UART log is covered the same way (a fake console emitting `log_view`, a fake serial Arc emitting an `rx` group). Neither was run against
  real hardware. `python tools/hw_otii.py` checks any of the connections (`--connection app|auto|arc|core`, default `app`; it only reads
  unless `--output-test`, which switches the output on at 3.3 V for a few seconds).

## Battery simulation

*Tabs > Open tab > Battery Simulation* turns a PPK2 (source mode), an Otii Arc or a programmable supply into a **battery emulator** for
DUT tests. The tab is three columns of cards; the datasheet import and the model library are **modals** (*Tools* menu).

* **Left - Battery Model, Temperature Sensor, Initial Battery State, Start, and Battery Info.** Pick a model (or *+ Add*: import a datasheet,
  enter one by hand, import a model file); the summary card shows its name, whether it is *Predefined* / *Imported* / *Draft*, chemistry,
  capacity and voltage. Choose the temperature sensor (any instrument channel in degrees C, or a manual value that is also the fallback) and see
  its reading, set the initial state of charge and temperature, choose the instrument that acts as the battery and press **Start Simulation**
  (the menu next to it: advanced setup - initial state as mAh used or open-circuit voltage, load behaviour, DUT minimum voltage, time
  acceleration, what happens when the battery is empty). The **Battery Info** panel below shows the selected battery as *Model* (electrical
  characteristics, temperature range, cut-off, the estimated simulation dynamics), *Datasheet* (where it came from and every value taken from it,
  with its page) or *Parameters* - chosen from the panel's options menu (⋮ > Show) - and every value has a **provenance dot** (datasheet,
  from graph, estimated, manual) with its source in the tooltip.
* **Centre - Runtime.** Five read-outs: *Elapsed Runtime* (of the expected total), *Remaining Runtime* (with its uncertainty and a confidence
  word; the tooltip lists the reasons), *Remaining Capacity* (usable mAh of nominal, and the state of charge), *Battery Voltage* and
  *Temperature*; a chart with *Voltage* (current and state of charge on extra axes), *Current*, *SoC* and *Temperature* tabs; the model's
  picture, the simulation status (load profile, instrument output) and *Pause / Stop / Reset*; and the *Recent Events* (started, paused,
  temperature and load changes, every 5 % of charge, warnings, battery empty). The chart's view (voltage with current and charge, or any
  one of voltage, current, state of charge, temperature) is chosen from its options menu, as are the views of the two curve cards on the right.
* **Right - Battery Model Curves** (the datasheet's discharge curves with their C-rates, or the engine's prediction at another
  temperature, and the live operating point) and **Temperature Effect** (capacity against temperature, voltage against temperature, capacity
  against current). The *Datasheet* view of **Battery Info** also gives the source, data type and confidence of the model.
* **Tools > Battery datasheet import...** (also *+ Add* and the card menus): a guided modal. **1 Datasheet** - drop or open a PDF; its text
  and vector graphs are read locally and the dialog shows what was found, the graphs with their grid lines tagged, the datasheet text and
  *exactly what an LLM would receive*. **2 Interpret** - an LLM says which sentence is which parameter and what each curve is: Claude through
  the Anthropic API (after an explicit consent, with a preview of what is sent; the key is read from `ANTHROPIC_API_KEY` or typed in and
  never saved), any other LLM through *Copy prompt* / *Save chart images* / paste the JSON answer, an interpretation file, or an empty model
  to fill by hand. **3 Review** - parameters grouped like the model panel, each with its datasheet quote and a provenance dot and editable (an
  edit becomes *manual* and keeps the old source); the curves (each can be left out); the issues found; *Run checks*; and **Verify on the
  datasheet**, which draws the digitised points back on the datasheet's own chart so you can see them sit on the lines. The numbers on the
  curves are **measured from the PDF's own drawing coordinates**, not read by the model; a quote that is not in the datasheet text, a
  value that is not in its quote, a wrong grid labelling or swapped curves are reported instead of accepted. *Approve and add to library*
  needs the review box ticked. A scanned PDF (no text, no vector graphs) cannot be read automatically. Needs `pip install pypdf`.
* **Tools > Battery model library...** (also *View details*): every model with its parameters and curves, editing of user models (curves
  by table or paste from a spreadsheet), duplicate / delete / export / import, *Run checks*, and approval.

**What the simulation does.** The cell is a state `x` (the fraction of the capacity *at the present rate and temperature* that has been
drawn): drawing charge advances it by `charge / capacity(rate, temperature)`, so a cell that gives 1200 mAh at 1 mA and 720 mAh at 300 mA is
spent faster at high current, and a change of load keeps what was already drawn. The capacity follows the current averaged over 60 s, so a
pulsed load costs what its average costs. The voltage is read from the datasheet's discharge curves, interpolated between the known
currents and shifted by the datasheet's stable-phase voltage against temperature; it is the open-circuit voltage minus a drop of which
40 % appears at once and the rest builds up with an 8 s time constant, so a steady load settles exactly on the datasheet curve. The
remaining runtime runs the rest of the discharge forward for the load observed over the last 5 minutes (constant current or constant
power) to the cut-off voltage - or to the DUT's own minimum voltage, also under the peak current. It states an uncertainty from the kinds of
the numbers behind it (graph-read curves, estimated parameters), extrapolation (a load above the highest measured curve, a temperature
outside the data), the variation of the load and how briefly it has been observed.

**What the instrument is asked for, and what it cannot do.** The loop runs every 0.25 s: measure the load current of the interval from the
instrument's own current stream (a supply: its current reading), advance the engine, command the voltage - clamped to the instrument's range
(PPK2 0.8-5 V, Arc 0.5-5 V, a supply 0 V to its limit) and only when it changed by 2 mV. A battery voltage below the instrument's minimum, a
load above its current limit, a silent current stream or a sensor that stopped answering is shown in the card, not hidden. Because the
supply is commanded about four times a second, it follows the *average* of the load and its slow voltage response, **not microsecond
current pulses**; the instrument's own regulation decides what happens within a pulse. Starting asks for confirmation (the instrument
outputs voltage onto what is connected); stopping leaves the supply at its present voltage; when the battery is empty the DUT supply is
switched off (or left, as chosen).

**Temperature input.** Any instrument channel that measures degrees C: the climate chamber's actual temperature, a multimeter in temperature
mode, or a fixed value that is also the fallback while the sensor is silent for more than 15 s.

**Limits of the built-in CP502440 model** (the *Battery Model* panel lists the details): the datasheet gives discharge curves at 23 C for
1, 10 and 300 mA, the stable-phase voltage against temperature for the same currents (-40 to +70 C; the 300 mA curve ends at -28 C where
it falls below 2 V) and a handful of printed values. It gives **no capacity-against-temperature table and no internal resistance**, so
the capacity at other temperatures is derived from the voltage curves, the drop under load comes from the curves, and the split between
instant and slow drop, the relaxation time and the averaging time are *estimated* - which is why the runtime estimate carries an
uncertainty (typically +-7 % at 23 C, more in the cold or above 300 mA). Self-discharge and the storage graph are not simulated. Everything
was tested with simulators (a simulated PPK2, Otii Arc, supply and chamber) and against the model's own curves; **nothing was compared with a
real cell discharged on a bench**.

## Browser view (headless)

Run the application without a window and operate it from any web browser on the network:

```bash
python -m app --headless --web 8765 --web-host 0.0.0.0 --web-password "a long password"   # then open http://<this computer>:8765
python -m app --headless --simulate --web 8765 --web-view-only                             # look only (a password is generated and printed)
AMPERSIFT_WEB_PASSWORD="..." python -m app --headless --web 8765 --web-host 0.0.0.0 --web-cert cert.pem --web-key key.pem
```

* `--headless` uses Qt's offscreen platform (no window on this computer); `--web` also works with a normal window.
* The browser gets a live **picture** of the application (the window plus any dialog, menu or tool tip, about 8 frames per second,
  nothing is sent while no browser is watching) and sends back **mouse and keyboard**: tabs, menus, the Sweep chart,
  dialogs, typing. A modal dialog blocks the window behind it, a click outside a menu closes it.
* **Password**: `--web-password`, `--web-password-file FILE` or `AMPERSIFT_WEB_PASSWORD` (at least 8 characters; if none is
  given a random one is generated and printed). It is checked with PBKDF2 in constant time, the browser receives a random
  `HttpOnly; SameSite=Strict` session cookie (12 h sliding), five wrong passwords lock an address out for 30 s, doubling each
  time. Failed logins, lock-outs and refused requests are logged to the console.
* **Network**: the default address is `127.0.0.1` (this computer only); `--web-host 0.0.0.0` opens it to the network and
  prints the URLs. **Without `--web-cert` / `--web-key` the traffic - the password included - is not encrypted**; on a
  network you do not fully trust use HTTPS (a self-signed certificate is fine:
  `openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem -days 365 -subj /CN=ampersift`) or an SSH tunnel
  (`ssh -L 8765:127.0.0.1:8765 host`). Windows may ask to allow the program through its firewall.
* **Interactive means powerful**: whoever signs in can start / stop sources, run **Automation buttons (they execute shell
  commands)**, drive the PPK2's **supply voltage** and switch the **output** of a power supply or an Otii Arc. Use `--web-view-only` when people should only watch.
* `--web-size 1600x900` sets the window size (headless default 1536x960; the window cannot be smaller than its layout needs,
  about 1370-1430 px wide), `--web-fps` and `--web-quality` trade smoothness and bandwidth, at most 4 browsers watch at once.
* Not a remote desktop: it is a picture stream (the window's pixels, not HTML), so expect a few frames per second and a
  little delay; there is no clipboard or file transfer.

## Using it

**Chart** (click it first for keyboard shortcuts): drag = pan, wheel = zoom time, Ctrl+wheel = zoom current,
Shift+drag (or the *Select* toggle) = select a time window, click = select a time, double-click / `F` = fit,
`Y` auto-Y, `L` log axis, `Space` freeze, `M` marker, `T`/`A`/`R` annotate, `Esc` leave tool / clear selection, right-click = context menu (markers, annotations,
export, playhead). *Follow* tracks the newest data (or the playhead during replay) at the zoom the chart has when you switch it on - zoom to 2 s, press *Follow*, and it keeps showing the last 2 s (the *Window ▾* menu chooses a length instead). Orange/red shading marks
data-loss intervals. *Logic* adds digital lanes; choose channels under `⋯ ▸ Logic channels`.

**Synchronisation:** each panel has a *Sync* selector. Panels in the same group share the options ticked in
`Tools ▸ Sync groups…` (zoom/pan, cursor, selection). *Independent* navigates on its own. Which traces/UART sources
take part is each panel's own selection (`Traces ▾`, `Sources ▾`). Charts can mix devices and recordings.

**UART log:** virtualised table (only visible rows exist), unified or per-source, text/regex filter, `F3` find next,
time as session seconds / wall clock / Δ, right-click for copy, markers, "create pattern rule from this line", export.
Pattern rules (`Tools ▸ UART event rules…`) turn matching lines into events: highlighted in the log, drawn on charts,
usable as correlation references.

**Analysis panel** works on the selected window (or the chart's visible range):
*Statistics* (min/max/mean/std, duration, charge, energy; M/C/E tags), *Peaks* (threshold, merge gap, minimum
duration; table + markers on the chart), *Sleep / active* (automatic or manual threshold; sleep/active current, duty
cycle, wake interval), *Correlation* (logic edge, pattern hit or marker vs. current events and nearest UART lines).
**Compare** panel: pick window A and B from any chart selection (same device, different devices, different
recordings), get a delta table and an overlaid plot. **Events** panel: markers, annotations, pattern hits, edges,
imported events, protocol decoding.

**Power States** card (*Add panel ▸ Power and analysis*): where the current goes. It finds the distinct currents a device runs in - sleep, listen,
transmit ... - as the modes of the histogram of the current on a logarithmic axis (at most 2 to 8 of them, at least 25 % apart), cuts a live
window (the last 10 s / 60 s / 10 min), everything or a chart selection into stays in them (a blip shorter than the *Minimum stay* is absorbed by its
neighbours), and shows per state the current, the share of time, the visits and their length, and the share of the charge and energy. A bar chart
shows time against charge; the summary gives the average current and, from the capacity, usable share and self-discharge you set under *Battery…*, how
long the battery lasts. *Pin as A* keeps a result as the reference: what the card shows afterwards (another device, another recording, the same device
after a change) is compared with it state by state - change of current, of the share of the time, and of what each state adds to the average - with a
one-line verdict and the change in battery life. States are an estimate of which samples belong where; the figures of each stay are exact statistics of
its samples; energies need a supply voltage (set under *Battery…* or known in source mode). Analysis: `app/analysis/power_states.py`; scripts:
`ampersift.power` - `states`, `battery_life`, `what_if` (what a shorter or cheaper state would save), `compare`, `event_energy` (what each "TX done" line
costs: the energy of the window around every event, the sleep floor taken away), `cycle` (the duty cycle of a device that wakes again and again: how often, how
steady, and the average cycle on a time axis with its spread) and `battery_runtime` (how long a battery *model* lasts - discharge curves, temperature, the
voltage drop under peaks - for the load a `states` or `cycle` analysis found) ([docs/SCRIPTING.md](docs/SCRIPTING.md#power-analysis-appower)).

**Units and honesty:** µA internally; auto-scaled for display. *Measured* = direct statistic of samples. *Computed* =
exact function of measured samples (charge = mean × time). *Estimated* = depends on an assumption: **energy needs a
supply voltage** - known in source mode (the set voltage, marked *set*), otherwise only shown if you enter one
(*assumed*); sleep/active classification and peak thresholds are heuristics.

**Exports** (`File ▸ Export`, panel buttons): raw or decimated power CSV for a selection, UART rows (filtered) CSV,
statistics / peaks / periods / correlation CSV, analysis JSON (values with unit and basis), and **"current window as a
new recording"**.

**Scripts** (`Tools ▸ Scripts`): write Python in the editor, `import ampersift`, press **Run** (`F5`; **Stop** `Shift+F5`). The many samples in
*Examples ▾* (PPK2, UART, oscilloscopes, supplies and meters, sweeps, recording, the window, whole recipes) use simulated devices. The script runs off the GUI thread; what it prints appears in the console and a failure marks its line.
The reference and the rule "every new feature must also be exposed to scripting" are in [docs/SCRIPTING.md](docs/SCRIPTING.md).

## Configuration

Stored in `%APPDATA%\ippk` (Windows) / `~/.config/ippk` (override: `IPPK_CONFIG_DIR` or `--config-dir`) as
`settings.json` (versioned, atomic writes, corrupt files are set aside and defaults loaded): saved sources, **named
acquisition profiles** (`Acquisition ▸ Profiles`), **workspace presets** (`View ▸ Workspaces`), pattern rules, sync
groups, **automation buttons** (`automations`), **saved voltage programs** (`voltage_programs`), the sidebar split
(`sidebar_split`) and preferences (`retention_s` raw seconds kept live per PPK2 - default 120 s ≈ 48 MB; `max_log_lines`;
`refresh_hz`; `live_window_s`; `display_downsample`; `chart_points_per_px`; `recordings_dir`). The last layout is
restored at start. Environment: `IPPK_CONFIG_DIR`, `AMPERSIFT_WEB_PASSWORD`.

Live memory is bounded by those preferences. To keep more than the live window, **record**; open the recording to
analyse hours of data without loading it into memory.

## Accuracy and limits

* Time base: `time.perf_counter_ns()` for every source. PPK2 sample times come from a device-clock model, not packet
  arrival: ≲1 ms after a ~2 s start-up transient (first ~2 s after connecting: up to ~15-20 ms - real devices build a
  USB backlog at start). UART lines are timestamped on arrival (first-byte estimate) → bounded by the USB-serial
  adapter latency; set the FTDI latency timer to 1 ms.
* Dropped samples are *counted*: exact for queue overflow and for gaps the 6-bit sample counter can see; **estimated
  from timing** otherwise (the counter cannot see a lost multiple of 64 samples such as a whole 512-sample USB packet).
  Estimated losses are flagged and mark an uncertain interval; they never silently disappear.
* PPK2 currents can be **negative** (noise around zero). They are data: statistics include them; the log axis clips
  at 1 nA.
* Protocol decoding of logic inputs is limited by the 100 kSa/s sampling (UART up to ~25 kBd).
* **Calibration**: current is computed with the formula and the calibration entries of Nordic's own app (compared with its
  source; `tests/test_nordic_parity.py`). Like Nordic's, an entry that is missing, `NaN` or 0 falls back to the default
  (this unit reports `Calibrated: 0` and `-nan` for some entries), and the supply voltage in the formula follows the voltage
  actually set. Two deliberate differences: lost samples are counted exactly without discarding neighbours, and a corrupt
  range field is clamped to range 4 (Nordic's yields NaN). Neither app can see a lost multiple of 64 samples from the counter.
* **Energy** is integrated piece by piece when the supply voltage changed during the window (a Sweep program), with
  each piece's own voltage; in ampere mode it needs an assumed voltage.
* **Real-time**: the PPK2 reader runs in its own process, so a busy or slow UI cannot lose samples; on a very slow display
  the UI itself gets less frequent (the refresh rate adapts down).

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| *Cannot open COMx* | another program holds the port (nRF Connect Power Profiler, a terminal) - close it; check the cable |
| Connect works but *no calibration data* | wrong COM port (PPK2 has two interfaces - try the other), or the device is mid-stream: unplug/replug |
| State `stalled`, then reconnect | no data for 3 s (configurable); USB hub/power issue. Dropped data is counted, valid data is kept |
| Orange/red shaded spans on the chart | data loss (red = counted exactly, orange = estimated from timing) |
| UART lines appear late vs. current | USB-serial latency timer (FTDI: set to 1 ms), or the target buffers its log output |
| Energy row missing | ampere mode has no known supply voltage: tick *Assume supply voltage* in the Statistics tab |
| *No clear sleep/active separation* | the window has one current level (or noise); choose a manual threshold |
| Chart empty after opening a recording | click **Fit** (`F`); the first/last seconds can be outside the follow window |
| Boxes instead of text in headless runs | headless Qt needs `QT_QPA_FONTDIR` (`--headless` sets it on Windows) |
| Browser view: "Too many attempts" | five wrong passwords lock an address out for 30 s (doubling); wait, or restart the application |
| Browser view not reachable from another computer | started without `--web-host 0.0.0.0`, or the firewall blocks the port (Windows asks the first time) |
| Browser view: 401 / signed out | the session cookie lasts 12 h of inactivity, or the password changed (restart) - sign in again |
| *Cannot reach Otii at 127.0.0.1:1905* / *Otii Python client is not installed* | start the Otii application, log in, reserve an Automation Toolbox licence, enable its TCP server; `pip install otii-tcp-client` |
| *No answer to 'MEAS1?'* / *not an OWON XDM multimeter* (or SPE supply) | wrong COM port, another program (the instrument's PC software) holds it, or the instrument is switched off; the USB serial port must run at 115200 baud |
| Window cannot be made narrower than ~1400 px | the dashboard's header and toolbars need that width today; use `--web-size` / a larger window |
| Sweep "refused" | the device must be connected; a PPK2 must be in **Source** mode (the card offers *Switch to Source mode*); steps must be inside the device's range |

## Tests and tools

```bash
python -m pytest                        # full suite (~5 min; the memory and UI tests run real-time simulations)
python -m pytest tests/test_analysis.py # fast subset
python -m pytest tests/test_scripting.py tests/test_scripting_ui.py tests/test_scripting_coverage.py   # scripting (simulated devices)
python tools/bench.py [minutes]         # decoder / bridge / long-recording benchmarks
python tools/memcheck.py [seconds]      # long-run RSS under 4 devices + recording
python tools/hw_validate.py --detect    # list ports; then --ppk COM5 [COM7 …] --uart COM9 [--unplug-test]
python tools/hw_app_check.py COM4 15    # whole stack on one real PPK2 (ampere mode, read-only)
python tools/hw_instruments.py --meter COM8 --psu COM9   # the OWON multimeter / power supply (reads only unless --output-test)
python tools/hw_otii.py                 # the Otii Arc / Arc Pro through the running Otii application (reads only unless --output-test)
python tools/build_battery_library.py "<datasheet.pdf>"   # rebuild the built-in HCB CP502440 model from its datasheet (needs pypdf)
python tools/hw_otii.py --connection core   # ... or natively through otii_core.exe (arc / auto for the direct USB serial path)
python tools/shot_features.py <dir>     # headless screenshot tour of the UI
python tools/shot_cards.py <dir>        # dashboard with annotations, hover, minimized tray, maximized card, Devices tab
python tools/hw_ui_check.py COM4 30     # the WHOLE application on a real PPK2 (ampere, read-only); --record --devtab --big --devices
python tools/hw_luxprobe.py --list      # the cameras Qt lists (none is opened); --camera NAME --profile FILE reads a real one, --simulate the virtual panel
python tools/hw_features.py --list      # then --ppk "NAME" --scope "NAME" --publish --record: power states, scope mask / limit tests, Prometheus / MQTT, rolling recording (read-only)
python tools/sync_client.py --check     # the ampersift-client package (clients/python) is the application's client; without --check it copies them over
python tools/make_icon.py               # regenerate the application icon files
python tools/build_exe.py               # build the portable dist/Ampersift.exe
```

Measured on the development machine (Windows 11, Python 3.13):

| | |
|---|---|
| PPK2 decode | stock `ppk2-api` 0.83 MSa/s (12 % of a core at 100 kSa/s) → this project 7.0 MSa/s (1.4 %), identical output |
| UI refresh with 4 devices @ 100 kSa/s + chart (log axis) + log + analysis | 9.9 ms mean, 15.5 ms p95; event-loop stall ≤ 61 ms; every device 100.0-100.5 kSa/s; 0 drops |
| 10-minute recording (60 M samples, 240 MB) | open 0.2 s; whole-file envelope 0.13 ms; exact whole-file statistics 0.09 ms; 300-event peak search 39 ms |
| Memory, 4 × 100 kSa/s + 2 UARTs + recording, 70 s | 60.3 → 60.6 MB after warm-up |

## Layout

```
app/battery/   battery models (with provenance), simulation engine, runner, library, PDF extraction, AI import
app/core/      clock, ring buffers, units + measured/computed/estimated, errors + health, events
app/devices/   transports (PPK2, serial, simulated), PPK2 reader process, numpy decoder, clock model, workers, manager,
               voltage programs, log hub, bench instruments (SCPI links and drivers), Otii Arc client
app/storage/   PowerStream (ring + pyramid + voltage steps), SeriesStream (instrument readings), logs, Session,
               Recorder / open_recording, exports
app/analysis/  peaks, sleep/active, logic edges, decoders, correlation, comparison, rules, external events
app/config/    settings, profiles, workspace presets
app/ui/        PyQt6 + pyqtgraph: main window and window chrome, workspace, panels (chart, log, voltage, device control ...),
               sidebar, automation, annotations, image export, colour swatches, sync bus, playback
app/scripting/ the `ampersift` module scripts import (facade over the manager, storage and workspace), the script runtime, the GUI link
app/web/       browser view: screen capture + input replay, HTTP server, password / sessions
tests/  tools/ (benchmarks, hardware checks, screenshots, build_exe.py)  docs/  .github/ (CI, release, templates)
```

Docs: [ARCHITECTURE](docs/ARCHITECTURE.md) · [SCRIPTING](docs/SCRIPTING.md) · [CONTROL_API](docs/CONTROL_API.md) · [RECORDING_FORMAT](docs/RECORDING_FORMAT.md) ·
[HARDWARE_VALIDATION](docs/HARDWARE_VALIDATION.md) · [Device protocols](docs/protocols/README.md) · [CONTRIBUTING](CONTRIBUTING.md) · [SECURITY](SECURITY.md)
