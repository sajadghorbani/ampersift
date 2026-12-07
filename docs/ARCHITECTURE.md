# Architecture

## Layers

```
 devices/            storage/                       analysis/               ui/ (PyQt6 + pyqtgraph)          web/
 ─────────           ────────                       ─────────               ──────────────────────           ────
 transports ──┐      PowerStream  (ring + pyramid   stats (exact, in         panels (chart, log, voltage,     capture (window
  PPK2 / UART │        + voltage steps)               PowerStream)             device control, analysis,        -> JPEG, input
  / simulated │      LogStore / FileLogStore         peaks / segments          events, compare)                 replay)
 reader proc. │      EventStore                      logic edges / decoders   workspace (tabs + docks)         server (HTTP,
 decoder      │      Session  (one dataset)          correlate / compare      sidebar, automation              login, TLS)
 clock model  ├────► Recorder ─► files ─► open_recording   rules / external   window chrome, annotations,     auth
 workers      │      export (CSV/JSON/window)                                  image export, sync bus
 manager      │
 voltage prog.┘
        core/: clock, ring buffers, units+basis, errors+health, events   config/: settings, profiles
```

* **Everything outside `ui/` is Qt-free** and is exercised by the test-suite without a display (`scripting/` too, except `host.py`).
* `ui/` only reads: panels query `Session` objects through bounded, O(pixels) calls; workers never touch widgets.
* A *live* session and an *opened recording* are the same `Session` type (ring buffers vs memory-mapped files), so
  charts, analysis, export and sync behave identically for both.

## Data flow of one PPK2

```
USB ─► reader thread ───────────────► bounded queue ───────────────► processor thread ─► PowerStream ─► Recorder
       read bytes, align to           (400 chunks;                    numpy decode,        ring + pyramid  (own files,
       whole 4-byte frames;           put(timeout) = backpressure;    clock model,         + time map      same listener)
       never decodes                  on timeout the chunk is dropped sample-counter
                                      and counted EXACTLY)            gaps, run handling
```

* One supervised thread per source (`SourceWorker.run`): connect → pump → on error record (timestamped, tagged
  with the source, with an actionable hint) → backoff → reconnect. An exception in one worker cannot reach another.
* Valid data survives failures: on close the processor drains its queue into the stream first; the recorder writes
  as data arrives, so a crash loses at most the last ~1 s.
* UART: reader thread → `LineAssembler` (line start time = chunk arrival − wire time of the bytes after it) →
  `LogHub`, a single consumer that reorders by timestamp over a 25 ms window and appends to the `LogStore`, applies
  pattern rules, and feeds the recorder. No worker ever waits on another.

## Time and synchronisation

* One `SessionClock`; every timestamp is integer ns of `perf_counter_ns()` minus the session start. Wall time is
  stored only as metadata.
* PPK2 samples are hardware-timed but arrive in USB packets with variable latency. `ClockMapper` models
  `t(i) = offset + i·dt` with `offset` = lower envelope of `arrival − end_index·dt` (latency is never negative), with a
  150 ppm upward creep so a slightly slow device clock is tracked. Result (simulated, ±4 ms jitter): < 0.7 ms error;
  **real PPK2**: arrival offset settles within ~2.5 ms after ~2 s.
* **Start-up backlog (measured on a real PPK2):** for the first ~1.5 s the host reads slower than the device produces
  (backlog up to ~300 ms in the driver) and then drains. That is latency, not loss, so no loss is declared for the first
  4 s, and timestamps in the first ~2 s may be up to ~15–20 ms late.
* **Loss accounting**, from most to least certain: (1) queue overflow - exact count, NaN-filled; (2) the PPK2's 6-bit sample
  counter - exact for gaps that are not a multiple of 64 (hardware-verified present on the tested PPK2); (3) timing -
  *estimated*; needed because the counter cannot see lost multiples of 64 samples (a lost 512-sample USB packet is
  invisible to it). Estimated losses start a new run and are recorded as an uncertain interval, shaded orange.
* UART timestamps are arrival times (±USB-serial latency: set the FTDI latency timer to 1 ms). The UART/power offset is
  therefore bounded by the adapter latency, which no software can remove.

## Memory model (bounded by construction)

* Live: per stream a float32 **ring** of `retention_s` of raw samples (default 120 s = 48 MB), plus pyramid ring levels
  that keep progressively longer overviews (≈ 8 h at the coarsest level) in ~2 MB each. Memory is fixed when the stream
  is created. Live log: ring of `max_log_lines`.
* Recording: files on disk; reading memory-maps them. A 10-minute / 60 M-sample recording opens in ~0.2 s.
* **Measured:** 4 × 100 kSa/s + 2 chatty UARTs + recording for 70 s - RSS 60.3 → 60.6 MB after warm-up
  (`tools/memcheck.py`, enforced by `tests/test_memory_and_settings.py`).

## Display decimation vs raw data

`PowerStream.query_envelope(t0, t1, max_points)` picks the coarsest pyramid level whose block ≤ one display column
(or reads raw for narrow windows) and returns min/max/mean per column - so a 1-sample spike stays visible at any
zoom (tested). It only *reads*; raw samples are never altered (tested bit-exact before/after). Statistics, peak search
(block-skipping) and sleep/active segmentation use the same pyramid and are exact where the spec says so.

## UI technology

PyQt6 + pyqtgraph. Charts are fed by envelope queries, not by samples: a device-second at 100 kSa/s costs ~0.32 ms and
yields ~2000 min / max columns. With 4 devices streaming into a chart, a log and the analysis panel the refresh takes
9.9 ms on average (15.5 ms p95) with event-loop stalls ≤ 61 ms. The UART log is a `QAbstractTableModel` that
materialises only visible rows; layouts are `QDockWidget`s (split / stack / tab / float / resize / save + restore).
PyQt6 is GPL (see README).

## Why the PPK2 reader is a separate process

The PPK2 pushes ~400 kB/s without flow control; a host that does not read for a few tens of ms loses whole USB packets.
In one Python process the reader thread needs the GIL after each read, and PyQt holds the GIL while painting, so a busy
dashboard can starve it. `devices/proc_reader.py` runs `Ppk2Transport` in a child
process that only does *read → timestamp (perf_counter_ns, same clock) → forward* and buffers in memory when the parent
is slow; the parent decodes and stores at its own pace. Failures in the child (open errors, disconnects) are mapped back
to the same exceptions, so the worker's reconnect logic does not depend on where the port is read. `Ppk2Params.isolate_reader=False`
selects the in-process reader. The UI additionally self-limits its refresh rate (`MainWindow._pace`) and
antialiasing is off for the dense envelope curves.

## Supply control (source mode)

`devices/voltage_program.py` (Qt-free): `Program` (steps, repeat, end action), the text syntax (`parse_text` / `format_text`),
`schedule()` (every voltage change, lazily - loops can be endless; ramps become 10 mV / 100 ms steps) and `VoltageRunner`
(its own thread, monotonic clock, pause / stop / start-at-step, errors end the run visibly). A step reaches the device as
`SourceManager.set_source_voltage` → `PowerWorker.command` (executed on the worker thread, the only one that talks to the
transport) → `Ppk2Transport` (or, with the reader process, a command message the child executes and acknowledges while the
sample stream keeps flowing). The manager validates (PPK2, source mode, running, 800-5000 mV), records the step on the
stream (`note_voltage`, so `PowerStream.stats` integrates energy per constant-voltage piece) and adds a marker event
(`data.voltage_step`); recordings store the initial voltage and the events, and the steps are rebuilt when one is opened.

## Bench instruments

The instruments are slow request / answer devices, so they are not power streams. Kinds and models: `meter` (OWON XDM1041 on a USB
serial port, Keithley DMM6500 over LAN or VISA), `psu` (OWON SPE6053, Korad KD3005P, East Tester ETP3000A series; `PsuParams.limits()` gives the model's voltage
and current limits, `PsuParams.output_switch()` whether it has an output on / off switch), `attenuator` (Mini-Circuits RC4DAT / RC8DAT family, 4 or 8 channels by model - `specs.ATT_MODELS` -, HTTP over Ethernet) and `chamber` (Vötsch VT 4002 climate
chamber, RS-232; see *Climate chamber* below).

* `devices/scpi_links.py`: the *links* - `SerialScpi`, `TcpScpi` (raw socket), `VisaScpi` (`pyvisa`, imported on use), `HttpLink`
  (`GET /<command>`, the body is the reply) and the `SimLink` base of the simulated ones; `devices/korad.py` has the Korad's own link
  (unterminated commands, spacing between commands) and `devices/east_tester.py` the ETP supplies' (`EtpLink`: LF lines, 0.2 s between
  commands, input cleared before a query; `EtpSupply` parses replies tolerantly and has no output switch). `devices/keithley.py: Dmm6500` and `devices/attenuator.py: Rc4dat` are the
  other drivers; `instruments.make_instrument(spec)` picks link and driver, `instrument_channels(spec)` the channels and
  `meter_ranges(model, function)` the range list shown by the UI.
* `devices/instruments.py`: a *link* carries text lines (`SerialScpi` for a real port, `SimXdmLink` / `SimSpeLink` for simulated
  instruments that answer like the real ones) and a *driver* (`Xdm1041`, `Spe6053`) turns commands into readings: `open()` identifies
  the instrument (`*IDN?` must name an XDM / SPE) and reads its state - it never writes to a power supply - `read()` returns one
  tuple of channel values, the other methods are user commands (`set_function`, `set_speed`, `set_voltage`, `set_current`,
  `set_output`). Only the worker thread touches a driver.
* `devices/workers.py: ScalarWorker`: one supervised thread per instrument on the common `SourceWorker` loop (connect, pump, reconnect
  with back-off). It reads, stamps the reading with the middle of the request / answer interval on the session clock, appends it to the
  source's `SeriesStream` and counts it as a sample for the rate display; three failed readings in a row end the connection. Commands
  from the UI are queued with `SourceWorker.command` (shared with the PPK2 worker) and run between two readings.
* `storage/series_stream.py: SeriesStream`: rows `(t_ns, value per channel)` in numpy arrays, bounded when live, complete when opened
  from a recording; `window()` returns a point-budgeted mean / min / max view, `stats()` exact statistics. The buckets of that view are cells of
  a fixed time grid (a width in 2^(1/4) steps, `bucket_ns`, edges at multiples of it), not equal shares of the readings: with shares, every
  redraw of a live chart moved all the boundaries and the old part of a fast meter's trace (765 readings/s at NPLC 0.01) changed shape each
  time; on the grid a reading keeps its bucket while the window slides and only the newest bucket changes. A multimeter changing function
  changes its channel's name and unit; `channel_history` keeps the unit of older readings.
* `SourceManager`: the instruments are added, connected and removed like any source (`_ensure_series`); `instrument_command` and
  `instrument_state` carry commands and the last known settings; `set_source_voltage` and `set_dut_power` also drive a power supply
  (0 V to the model's limit, output on / off), which is how Sweep programs run on one; a model without an output switch (the ETP
  series: the output is on while it is powered) refuses `set_dut_power` and `set_output` with the reason, the control page disables its
  Output button, the Sweep refuses the "switch the output off" end action for it and its card shows no ON / OFF pill; `set_attenuation` sets one or
  all channels of an attenuator (`set_attenuations` several channels to different values in one command) and `set_current_limit` a supply's current
  limit - each records the change as an event unless told not to (the steps of a ramp).
* Recording: `SeriesWriter` appends `series/<id>.bin`; `open_recording` loads it. See [RECORDING_FORMAT.md](RECORDING_FORMAT.md).

Instrument UI: the sidebar lists meters and supplies in *Devices* with their latest value (supplies also show the output state);
`panels/series_chart.py` (`SeriesChartPanel`, a `TimeAxisPanel`) draws one stacked plot per channel and takes part in the sync group;
`panels/devicectl.py` has a settings page per kind (PPK2, UART, multimeter, supply) and `panels/voltage.py` lists PPK2s and supplies as
devices of a program (the allowed range is the device's: 0.8-5 V, or 0 V to the supply model's limit; the runner never switches a supply's output on).

## Climate chamber

`devices/vt4002.py` drives a Vötsch VT 4002 through its ASCII protocol: frames `$` + address + command + `<CR>`, one reply per frame
(`I` read, `E` write, `F` read the active error, `Q` quit it). `parse_reading` splits an `I` reply generically (number pairs
nominal / actual, the last token of at least 16 `0` / `1` characters is the digital block; pair 0 is the chamber temperature, bit 1
start, bit 2 alarm, bit 3 Temper), so the reply layouts seen in the manual (5 pairs, 16 bits) and from a real VT 4002 in a community
driver (7 pairs, 32 bits) both work; `write_command` builds the `E` frame from a fresh reading (same number of nominals, digital
block as read with the input bits zeroed, Temper on, start bit as read unless a start / stop is asked for). `Vt4002Link` is the serial
line (9600 8N1, 2 s reply timeout, 100 ms between frames, optional `trace` callback), `Vt4002` the driver and `SimVt4002Link` a
simulated chamber (first-order thermal model, at most 3 K/min while running, both reply layouts, injectable alarm).

* Safety: opening and polling only read. A setpoint write keeps the start bit as read; only `set_run(True)` (the manager's
  `set_chamber(..., run=True)`) starts the chamber. An alarm is read (`F`) and shown as the health note `warning`; it is quit only by
  the command `quit_error`.
* `ScalarWorker` polls it like the other instruments: series channels `T` (actual) and `Tset` (nominal) in °C; `instrument_state` is
  `{"setpoint", "actual", "running", "error", "error_text"}`. `SourceManager.set_chamber(id, setpoint_c=None, run=None, mark=True)`
  writes setpoint and / or start bit in one frame (events `Setpoint 85.0 °C`, `Chamber started` / `Chamber stopped`, kind `external`,
  `data.chamber`), `set_chamber_setpoint(id, c, mark=True)` writes the setpoint only; `instrument_command` also takes `set_setpoint`,
  `set_run`, `quit_error`.
* `devices/temperature_program.py` (Qt-free, modelled on `voltage_program.py`): `Program` (segments of `Segment(c, duration_s, ramp)`,
  repeat, end action keep / initial / stop, `settle_tol_c`, `settle_timeout_s`), the text syntax (`parse_text` / `format_text`, e.g.
  `85C 2h, -20C 30min, ramp to 60C over 45min, settle 1C, repeat 3, then stop`), `schedule()` (ramps are software ramps: steps of at
  most 0.5 K at least every 10 s) and `ChamberRunner(set_setpoint, get_actual, on_finish, set_run=None, time_scale=1.0)`. With a
  settle tolerance the hold time of a constant step starts when `get_actual()` is within it; program time stands still while
  waiting, and a wait longer than `settle_timeout_s` ends the run with an error. A program never starts a chamber; the end action
  `stop` (through `set_run(False)`) is the only thing that switches it off. The panel that edits and runs programs is
  *Temperature Chamber Control*.

## Otii Arc / Arc Pro

`devices/otii.py: OtiiTransport` drives an Arc through the Otii application's TCP server with Qoitech's `otii-tcp-client` (optional
dependency, imported when the source opens). It sets the Arc up (voltage, maximum current, range, the `mc` channel and its sample rate),
starts a recording in the Otii project and, on every poll, fetches the samples added to that recording since the last poll
(`get_channel_data_count` / `get_channel_data`), in µA. `workers.py: OtiiWorker` appends them to the source's `PowerStream` with the
clock model's offset estimate (loss detection is switched off: the samples carry indices) and runs user commands between polls. The kind is
a *power source* (`POWER_KINDS`): the rest of the application treats it like a PPK2 without logic inputs. `SimOtii` implements the
client calls used, so the same transport runs in the simulator and in tests.

`OtiiWorker` takes whatever `make_otii_transport(spec)` returns, so two **native** connections (no Otii application, no licence) share
the same worker, chart, recording and replay. `devices/otii_direct.py` holds both, behind the same small transport interface
(`open` / `close` / `read_available` / `interval_s` / `info` / `state` and the supply commands):

* `ArcSerialTransport` - an Otii 2 Arc on its own USB serial port through the vendored `devices/otii_native/arc_serial.py`; the Arc's
  `d:` stream carries four samples per 1000 Hz line, so the pipe runs at a fixed 4 kSa/s;
* `CoreTransport` - an Otii 3 Arc / Ace through a headless `otii_core.exe` (vendored `devices/otii_native/core.py`). Otii 3's own USB
  link is an unpublished binary packet transport, so the core is the native bridge. A *samples* data view is bound to the recording
  (`session show_only` + `dataview <rec> <meas> samples`) and a `viewport fixed` window is kept moving over it (a 200 ms span requested
  every 10 ms, so the feed runs at ~90 updates/s regardless of the outline's coarse `range.to`); each
  window's `samples_view_binary` frame holds every sample of its range (Float32, SI amperes, `size` a byte count, de-duplicated by index).

`specs.OtiiParams.connection` selects `app` / `auto` / `arc` / `core` (`auto` prefers the serial port, else the core); a simulated Arc
always uses the application path's simulator. `nominal_rate_hz` is a fixed 4 kHz on the serial path and the configured sample rate
otherwise.

### The target's UART log

Both native transports also expose `read_log() -> [(recording_µs | None, bytes)]`, so an Otii source can carry the **target's own UART
output** into the same log pipeline as a dedicated UART source: `OtiiWorker` owns a `LineAssembler` and submits the lines to the shared
`LogHub`, which stores them in the `LogStore` and feeds the UART Logs panel, the pattern rules and the recorder. The source is registered
with `storage.session.SourceInfo.logs` (a UART source, or an Otii capturing its UART log), and `Session.uart_ids()` returns both kinds, so
every log consumer picks it up unchanged. `OtiiParams.uart_log` / `uart_baudrate` turn it on; the manager only sets the flag for a native
connection, because the Otii application's API cannot read its log.

The two backends differ in how the bytes are timed and framed:

* `ArcSerialTransport` (Otii 2) asks for the `rx` group in the `d:` stream (`uart on`, `uartbaud`, `setch rx`) and decodes it best-effort
  (`_arc_rx_bytes`); a `d:` line carries no recording clock, so its chunks are `(None, bytes)` and `OtiiWorker` stamps them at arrival, as
  for a UART source.
* `CoreTransport` (Otii 3) reads the `rx` **log** measurement of the Arc's companion `Uart` device with `logview` / `log_view`; those events
  carry a recording position in µs, so `OtiiWorker` places them on the session clock with the last sample frame it received
  (`_sync_ns + (time_us - _sync_pos_us)`) and they line up exactly with the current trace. A core event is one already-timestamped line, so
  it is fed to the assembler with `exact_first_ns=True` (no wire-time back-dating, which a serial read needs because its arrival stamp is
  the chunk's last byte). Ordering is critical: `session show <rx>` (make the log visible) must be followed by
  `dataview <rec> <mc> samples` (re-bind the sample view) or the core drops the current trace to a decimated `minmax` view.

## Battery simulation

`app/battery/` (Qt-free except `pdf_extract.render_png`) and `app/ui/battery_ctl.py`, `app/ui/panels/battery*.py`.

* `model.py: BatteryModel` is data: scalar parameters (`Value`: number, unit, **kind** `datasheet | graph | estimated | manual`, source text), a family of
  `DischargeCurve` (voltage against capacity at one current and temperature), `TempCurve` (stable-phase voltage against temperature),
  `CapacityPoint` and notes. `problems()` (unusable), `warnings()` (usable with caveats), JSON round trip, `uncertainty_sources()`.
  The library (`library.py`) is the built-in `app/battery/library/*.json` (read-only) plus `<config dir>/batteries/*.json`.
* `engine.py: BatteryEngine`: state `x` = fraction of the capacity at the present rate and temperature that has been drawn; curves are
  normalised to `x` and interpolated in log current (extended beyond the measured currents with the resistance the nearest curves imply, flagged);
  temperature shifts the curves by the datasheet's voltage-against-temperature (or interpolates curves measured at several temperatures);
  `V = Voc - r_inst * drop - d_slow` with a first-order relaxation, so a steady load settles on the datasheet curve. `estimate()` runs the
  rest of the discharge forward (closed form for constant current, iterated for constant power; brown-out under the peak current for a DUT minimum
  voltage) and `_sigma` combines the uncertainty of each cause. `checks.py` simulates a model against its own curves.
* `runner.py: BatterySimRunner` is the closed loop in its own thread (measure interval -> `engine.step` -> command voltage), with
  `InstrumentLimits`, a 2 mV dead band, a read lag so samples that have not arrived are not read, `LoadTracker` (time-weighted mean, peak, power,
  variation between 30 s blocks) and a history for the trace. The three callbacks are supplied by the controller, so the loop is tested with fakes.
* `ui/battery_ctl.py: BatteryController` (one per `AppContext`, `controller(ctx)`) holds the library, the selection, the setup (saved in
  `settings["battery_sim"]`) and the run; it maps the runner to the manager (`set_source_voltage`, `set_dut_power`, the instrument's
  `PowerStream.stats` or a supply's `I` channel, the temperature from any series channel in degrees C) and marks the run on the charts as events.
* `pdf_extract.py` reads a datasheet PDF with `pypdf` (optional dependency): positioned text and the page's **vector paths** (a small
  content-stream interpreter), finds plot frames (also frames drawn in pieces), dotted or ticked grid lines and coloured series, and digitises
  a series once each labelled grid line has a value (`fit_axis` refuses an uneven labelling). `ai_import.py` builds the prompt (text, chart
  list, rendered chart images with tagged grid lines), parses the LLM's JSON interpretation and turns it into a model **while checking it**
  (quote present in the page text, value present in the quote, curve family ordered by current); the Anthropic call is plain `urllib`.
  `tools/build_battery_library.py` builds the built-in HCB CP502440 entry with the same code.
* `summary.py`: data type, confidence, derived resistance, C-rate and the provenance sentence shown in the UI.
* The *Add panel to this tab* menu has one submenu per category (`workspace.PANEL_CATEGORIES`, `panel_menu_groups()`: every panel type once; a
  type that is not listed lands under *Other*).
* Panels, in three columns (`workspace.py` preset `batterysim`): `battery_setup.py` (model picker and summary card, temperature sensor, initial
  state, Start) and `battery_info.py` (the selected battery as Model / Datasheet / Parameters; the mode is a choice of the card's options menu,
  as are the views of `battery_chart`, `battery_curves` and `battery_effect` - the panels offer them through `fill_card_menu`); `battery_runtime.py` (`battery_runtime` read-outs, `battery_chart` with an overlay of voltage / current / state of charge on three axes,
  `battery_status` with quick actions, `battery_events` fed by `BatteryController.events`); `battery_views.py` (`battery_curves`,
  `battery_effect`). `battery_common.py` has the cards, chips, collapsible sections and key / value rows. The datasheet import
  (`battery_import_dialog.py`, a modal with a stepper, drag and drop, a preview of what an LLM would receive, method cards, grouped
  editable parameters, an on-datasheet verification overlay using the per-series calibration kept in `ImportContext.traces`, checks and
  approval) and the library (`BatteryLibraryDialog` hosting `BatteryModelPanel`) open from the *Tools* menu.

## Oscilloscope

A new family next to the power sources and the instruments: kind `scope` (`specs.SCOPE_KINDS`), data = waveform *frames*, not a
time series. The OWON VDS1022 / VDS1022I (through a user-installed package) and the Hantek 6022BE / 6022BL (native USB) exist so far,
behind a small interface so that SCPI / VISA bench scopes can be added. What differs between the families is data, not branches:
`specs.ScopeHardware` (`OWON_HW`, `HANTEK_6022_HW`, picked by `ScopeSettings.model` through `SCOPE_MODELS`) lists the sample rates,
ranges, couplings, trigger modes and sources, and whether a MULTI port and peak detect exist; `merge` refuses what the profile lacks, the
UI offers only what it has, and `SimScope` follows the profile of the model it simulates.

* `devices/specs.py`: `ScopeParams` (model, link native / package, firmware location - empty = the bundled one, VISA resource and timeout, frames per second, recording options, `run_on_connect`) and
  `ScopeSettings` - channels (`ScopeChannel`: enabled, coupling, probe, range at the probe tip, offset, software invert, label),
  `timebase_s` (frame duration; sample rate = 5000 / timebase, 100 MSa/s divided by an integer), roll (auto / on / off), peak
  detect, trigger (`ScopeTrigger`: source CH1 / CH2 / EXT, edge / slope / pulse, rise / fall, width compare, level(s), position,
  width, holdoff, sweep), MULTI port mode and run state. `merge(changes)` applies a partial dict and refuses impossible settings with
  the reasons; `normalised()` snaps to what the hardware offers. The settings live in the spec and are applied on every connect.
* `devices/scope.py`: `ScopeFrame` (session time of the trigger point, sample rate, trigger index, float32 volts per channel, clipped,
  triggered, roll, peak, the settings in force), the `ScopeDevice` interface (`open`, `close`, `apply`, `acquire(timeout)`,
  `roll_read`, `force`, `autoset`, `calibrate`, `read_flash`, `set_multi`), `Vds1022Device` (the user-installed `vds1022` package,
  imported on connect; see [protocols/owon-vds1022.md](protocols/owon-vds1022.md)) and `SimScope`.
* `devices/owon_native.py`: the OWON VDS1022 / VDS1022I without the `vds1022` package (`ScopeParams.link = "native"`, the default;
  [protocols/owon-vds1022.md](protocols/owon-vds1022.md)): command packets over one bulk OUT / IN pair, flash parsing (calibration tables,
  hardware version -> FPGA generation), FPGA upload, registers for the settings, 5211-byte data blocks, roll-mode ring; `make_scope` picks
  it unless the package link is chosen. `tests/owon_fake.py` simulates the scope and the USB bus.
* `devices/tek_dpo4000.py`: the Tektronix DPO4034 through PyVISA ([protocols/tektronix-dpo4034.md](protocols/tektronix-dpo4034.md)):
  `TekDpo4000Device` (USB-TMC / VXI-11, auto-detection through `list_resources()`, binary `CURVe?` with the `WFMOutpre` preamble, acquisition
  by `ACQuire:NUMACq?`, the scope's own measurements, autoset with a read-back). It is the first four-channel scope: the channel set, the
  record length (`ScopeSettings.record_length`, the frame is `record_length` points), acquisition mode / averages and the per-channel bandwidth
  limit are part of the hardware profile (`ScopeHardware.channels / record_lengths / tpd_list / acq_modes / bandwidth_limits / measurements`)
  and of `ScopeSettings`; the UI builds four channel cards and shows the extra controls only for a scope that has them. A scope that rounds
  its settings reports what it really has in `effective` and the worker adopts it (`ScopeWorker._adopt_effective`); one that runs / arms
  itself implements `set_run_state` (called when the run state changes) and one with measurements `measure(source, kinds)`
  (the `measure` scope command). `tests/tek_fake.py` simulates the instrument and `pyvisa`.
* `analysis/eye.py` and `ui/panels/eye.py`: eye diagrams. `EyeAccumulator` takes frames (levels, hysteresis edges, a unit interval from a bit
  rate or the edges and a least-squares clock fit, the waveform re-sampled on a clock-locked grid, a 2-D density with decay, `metrics()`);
  `compute_eye(frames, channel, ...)` is the batch form. The fold puts the crossings at whole numbers; the accumulator then draws them half a unit interval
  further (`shift` 0.5 for a span of 2 or more, `centered=False` switches it off) so the display is half an eye, a whole eye, half an eye - everything that reads
  the folded samples (`metrics`, the mask test, which takes `u = mod(x - shift, 1)`) works on the fold's own phase, so it does not depend on the shift, and the
  card draws a mask copy at every eye centre of the display, the halves at the edges included.
  Every sample is drawn in every unit-interval slot of the display (`span` copies, each one UI further: the sliding windows of a scope), so a signal that alternates - a
  square wave - shows both its phases and the edges cross in an X. A clock is folded on its whole period only when the bit rate given is its own frequency
  (`clock_gap`: at least four edges, every gap within 25 % of the median, the rate within 15 % of the period; `EyeAccumulator.clock`): the bit time is fitted from every edge,
  the phase is that of the rising edges, the falling edges' jitter is measured against their own mean phase, the eye height is read at 0.25 and 0.75 of the period and the
  eye width is at most 0.5; a change from clock to data starts the density again; and `eye_mask.evaluate` refuses a clock (its masks are for bit eyes).
  The plot sits on the scope card's `Graticule` (`scope_view.py`, given its own y range and 4 x `span` by 10 divisions): the display's voltage range is `grid_range`
  - ten divisions of a round number of volts (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8 x 10^n, as a scope's volts per division) that hold the accumulator's range, lines at whole multiples, a label at every line - and the colour table is transparent
  where there are no samples so that the grid shows through. The `eye` card follows a scope through the `ScopeStore` listener (which only queues the
  frame; `refresh()` folds as many as fit in a few ms) and keeps its options (`device`, `channel`, `bit_rate`, `ui_span`, `persistence`,
  `intensity`, `mask`, `mask_scale`) in the layout. Scripts: `scripting/eyes.py` (`ampersift.eye`, `Eye`, `scope.eye`, `Eye.mask_test`) and
  `workspace.eye / eye_metrics`.
* `analysis/eye_mask.py`: the eye mask test, pure NumPy. An `EyeMask` is keep-out polygons in the coordinates of one unit interval (`u` 0 .. 1, `level`
  0 = low rail .. 1 = high rail, so it does not depend on the volts) with optional `top` / `bottom` limits; `evaluate(acc, mask, allowed)` takes the
  share of the density that falls inside (even-odd point-in-polygon on the histogram's cell centres, the mask repeated in every eye of the span) and
  finds the margin by bisection on the polygons' scale about the eye's middle (about 20 ms for a 240 x 180 histogram, so the card repeats it at most
  every 0.3 s). `make(name | dict | polygons, scale, **shape)` is the one place that turns what a user gives into a mask (and says what is wrong).
* `devices/assets.py` and `app/assets/firmware/{hantek,owon}`: the oscilloscope firmware that comes with the application (sigrok's fx2lafw
  for the Hantek, GPL; OWON's FPGA images), found in the source tree and in a frozen build (`tools/build_exe.py` adds the folder);
  `default_firmware(family)` is what the dialog starts with and what an empty `ScopeParams.firmware` means.
* `devices/hantek6022.py`, `devices/fx2.py`, `devices/usbnative.py`: the Hantek 6022 without any vendor library
  ([protocols/hantek-6022.md](protocols/hantek-6022.md)). `usbnative` is a minimal USB layer (`UsbBackend` / `UsbDevice`: control and bulk
  transfers in and out, endpoint discovery from the configuration descriptor, a small error taxonomy) over WinUSB through `ctypes` on Windows and libusb-1.0 elsewhere; `fx2` parses Intel HEX / raw
  firmware and loads it into the FX2's RAM; `Hantek6022Device` runs a reader thread on the bulk stream, decimates by averaging,
  triggers in software and delivers the same `ScopeFrame`s as every scope. `tests/hantek_fake.py` simulates the chip and the USB bus.
* `devices/workers.py: ScopeWorker`: on the common `SourceWorker` loop; connect -> apply -> acquire according to the run state
  (*run* at about `fps` frames per second, *single* = the next triggered frame then *stop*, *stop*), roll chunks in roll mode.
  Commands (`set_settings`, `run`, `stop`, `single`, `force`, `autoset`, `calibrate`, `set_multi`, `read_flash`) run between two
  acquisitions; three failed acquisitions in a row reconnect. A frame waiting for a trigger does not stall the worker (the device
  gives up after 0.25 s and the worker asks again); a stall is only reported while running free (auto sweep or roll). The worker
  publishes a state dict (run state, status Trig'd / Auto / Wait / Stop / Roll, measured fps, sample rate).
* `storage/scope_store.py: ScopeStore`: a ring of the newest frames (200, bounded by bytes) and a roll buffer (2 M samples per
  channel, kept as the chunks that brought them; `roll_window` decimates with min / max per bucket like `SeriesStream.window`);
  listeners get every frame. `Session.scopes` holds the stores.
* `SourceManager.scope_command(id, name, *args)` / `scope_state(id)`; Run / Stop / Single / Autoset / Calibrate and a change of the
  MULTI output are events, other setting changes are not. Settings changed through the manager are saved in the spec.
* `analysis/scope_measure.py` (numpy): measurements (frequency, period, peak-to-peak, amplitude, top / base from the histogram,
  max / min, mean, cycle mean, RMS, cycle RMS, AC RMS, duty, widths, rise / fall time, overshoot / preshoot), phase / delay, cursor
  readouts, math channels, FFT (four windows, dBV or Vrms, peak list) and UART / I2C decoding of analog traces.
* Recording: frames (at most `record_fps` per second) and all roll data go to `scope/<id>.frames` / `scope/<id>.roll`; an opened
  recording reads its frames from the file when they are asked for. See [RECORDING_FORMAT.md](RECORDING_FORMAT.md).

## LuxProbe (camera)

A LuxProbe reads physical indicators from a camera picture ([LUXPROBE.md](LUXPROBE.md) has the user's view). Three layers, the first two without Qt:

```
 FrameSource ──► Pipeline ─────────────────────────────► Properties ──► SeriesStream (numeric: channels of the device)
 qt / opencv /    warp (4-point homography, per region)    value, text,    worker.state   (typed: scripts, control API)
 file / synthetic accumulate (max / min / mean / decay)    unit, type,     Events         (on_change)
                  adaptive threshold (lighting removed,     confidence,
                  contrast gate) -> Decoder -> smoothing    age
```

* **`app/luxprobe/`** is the headless core, numpy only, and never imports Qt (a test checks it): `config` (the profile: plane corners and regions, plain data that round-trips through
  JSON), `geometry` (homography; a region is sampled straight from the camera picture, with the sampling plan cached per profile), `imageops` (grey / HSV, box blur, area resize,
  Otsu / Sauvola, the morphological lighting estimate, glare mask; OpenCV optionally for the warp and blur), `accumulate`, `smoothing`, `pipeline`, `sources` (the `FrameSource`
  contract and registry), `synthetic` (a numpy rasteriser and a virtual panel photographed by a virtual camera: the simulated device and the test material), `neural` (the loader of the `.onnx` / `.tflite` classifiers behind the `neural_digits` / `neural_dials` decoders - onnxruntime or ai-edge-litert are imported only when a model file is opened - and the built-in digit network in numpy, `models/digits11.npz`, trained by `tools/train_digit_model.py`), `decoders/`.
* **Decoders are plugins**: a `Decoder` subclass registered with `@register_decoder` declares its settings (`Param` schema), the values it publishes (`Output`) and `decode(patch)`;
  the panel's form, the scripting checks and the profile validation are all generated from the schema. Plugins are loaded from `~/.ampersift/luxprobe` and from the entry point group
  `ampersift.luxprobe.decoders`.
* **The device** (`devices/luxprobe.py`): `LuxProbeDriver` owns the source and the pipeline and is used only by its worker thread (like every driver); `LuxProbeWorker` appends one
  row per analysed picture to a `SeriesStream` (one channel per numeric property; NaN while a region cannot be read), adds events, publishes `state` and keeps the newest picture for
  the card (`SourceManager.luxprobe_view`). Commands (`set_config`, `teach`, `set_controls`) run on the worker thread between two pictures; `set_config` also saves the profile in
  the source's settings. The Qt and OpenCV cameras are in `devices/luxprobe_sources.py` (Qt is imported when a source is opened; the Qt camera runs in the GUI thread).
* **The card** (`ui/panels/luxprobe*.py`, `ui/luxprobe_overlay.py`): the picture canvas, forms generated from the decoders' descriptions, the overlay painting shared with
  `LuxProbe.snapshot()`. It edits a copy of the profile, validates and commits each change to the probe, and keeps an undo history.
* **Scripting**: `scripting/devices.py: LuxProbe` and `scripting/vision.py` (`ap.vision`: decoders, cameras, model files, reading a picture without a device).

## Browser view (`app/web/`)

`capture.py` (GUI thread): `ScreenSource` composes the main window and every other visible top-level widget (dialogs, menus,
combo lists, tool tips) on one canvas, JPEG-encodes it when it changed (or a browser asked) and publishes it to a `FrameHub`;
a second timer drains the browser's input queue and replays it with `QTest` mouse / key functions on the widget under the
pointer (a drag stays with the widget that got the press; an open popup receives the events and is closed by a click outside;
a modal dialog blocks the window behind it). `server.py`: standard-library `ThreadingHTTPServer` (optionally TLS):
`/login` (form), `/stream` (MJPEG), `/frame.jpg` (one fresh frame), `/status`, `/input` (JSON events, validated and capped),
`/logout`; all but the login need the session cookie; `/input` also needs `X-Requested-With` and a same-origin `Origin`
(the policy is `Referrer-Policy: same-origin` - `no-referrer` makes browsers send `Origin: null` on a form post).
`auth.py`: PBKDF2 password check, server-side sessions, per-address lock-out. HTTP threads never touch Qt objects.

## UI structure

Modules of `app/ui/` by job: **shell** - `main_window.py` (frameless window, header, Tabs menu, refresh pacing), `chrome.py`
(title bars, dialog frames), `icons.py`, `theme.py`, `crash.py` (a Qt slot exception is logged, not fatal);
**workspace** - `workspace.py`, `docks.py`, `panels/`; **sidebar** - `sidebar.py`, `portpicker.py`, `automation.py`,
`colorpick.py`; **shared** - `context.py`, `sync.py`, `annotations.py`, `exportimg.py`, `widgets.py`.

* **Sweep** (`devices/sweep.py`, `devices/sweep_targets.py`, `ui/panels/sweep.py`; see [SWEEP.md](SWEEP.md)): `sweep.py` is the Qt-free engine -
  `Segment` / `Program` (values in thousandths of the unit), the text syntax, `Profile` (unit, range, resolution, how a ramp is cut, whether the
  device reads back) and `SweepRunner` (its own thread, monotonic clock, pause, settle-until-reached). `sweep_targets.py` lists what can be
  swept (`list_targets(manager)` -> `SweepTarget`s: PPK2 / Otii / supply voltage, supply current limit, attenuator channels, chamber
  temperature) and knows how each is applied, read back, switched off and described. The card keeps one `Program` per quantity with three
  synchronised views (text, table, graph); the card itself is the readout, the graph, Run / Pause and Config, the text /
  table / options are widgets parented to a modal `config_dialog`, so the logic is the same whether the modal is open or not. The graph is a
  single `ProgramItem` painting the steps; gestures come from `ProgramViewBox` (top edge = value, right edge = duration).
  `voltage_program.py` and `panels/voltage.py` are thin aliases for the old names; panel type / preset `voltage` open as `sweep`.
* **Widget library** (`ui/channels.py`, `ui/panels/w_base.py`, `w_indicators.py`, `w_plots.py`, `w_analysis.py`, `w_monitors.py`; see
  [WIDGETS.md](WIDGETS.md)): `channels.py` turns everything that produces numbers into *channels* (`list_channels(ctx)`; a `ChannelData` handle gives
  the newest value, a decimated window relative to now, raw values and an even-grid resample for spectra) and owns `UartFields`, which scans
  the lines of the live UART log for numbers (`parse_line`: key=value, JSON, CSV, labelled CSV, hex) once for every card (`ctx.uart_fields`).
  `ChannelPanel` is the common card: the channel / window menu, defaults, saved `keys` / `window_s` / `options`, a redraw every third UI tick;
  a card implements `build()` and `update_view(chans)`. `LogWidgetPanel` is the same for the cards that read the UART log directly (hex viewer,
  decoded messages, packet inspector). Panel types `w_*` are registered in `workspace.PANEL_TYPES` (four *Widgets* menu groups) and are kept
  out of the time-sync groups; the `widgets` preset lays out the dashboard.
* **Function Generator card** (`ui/panels/funcgen.py`, panel type `funcgen`; source kind `KIND_AWG` = "funcgen", an instrument kind, so the generic worker /
  sidebar / series-chart plumbing applies): one `ChannelColumn` per channel (header with the output switch, then Waveform / Modulation / Output tabs
  built from the Oscilloscope card's `SiBox`, `card`, `combo`, tab look and channel colours), a generator card (phase mode, frequency counter, lock,
  beep, backlight, sleep, factory settings), a preview (`preview` / `shape`: the carrier, two periods, per channel) and a top bar with the output state.
  Widgets only report: a change leaves as a partial dict through `ChannelColumn.changed`, `SourceManager.set_funcgen` validates and sends it
  (`devices/utg900e.py: Utg900e.set_channel`, in `ORDER`, output last) and the card shows what the instrument read back; the rows shown follow
  `utg900e.relevant()` (the waveform and mode decide). `Utg900e.read()` is one poll (frequency and amplitude of each channel, the counter) plus three
  background read-backs, so `state()` follows front-panel changes. `SimUtgLink` answers like the manual describes. Settings dialog: `FuncGenDialog`
  (USB serial / LAN / VISA); scripting: `scripting/devices.py: FuncGen`.
* **Attenuator card** (`ui/panels/attenuator.py`): `AttenuatorCard` (title, gear / refresh / connect buttons, a `ChannelCard` per channel in a `ResponsiveGrid`; no Apply button) is the whole of `AttenuatorPanel` ("Attenuator Control", used by the attenuator's device tab and the Instruments tab) and is also on Device Control's attenuator page (which then hides its tabs, status row and buttons); channel values are sent off the UI thread
  (`run_task`) a fifth of a second after the last edit and the card does not overwrite a value being edited.

* **Window chrome** (`ui/chrome.py`): the main window and every dialog are frameless. `DialogChrome` is an application-wide
  event filter: on the first `Polish` of a top-level `QDialog` it removes the OS frame, reserves a strip at the top and lays
  a `TitleBar` over it (so Qt's own message / input / file dialogs get it too). Native dialogs are disabled for consistency;
  colours are chosen with `ui/colorpick.py` (a swatch grid + `#rrggbb` field in a popup), not Qt's colour dialog.
* **One icon**: `ui/icons.py: app_icon()` paints the Ampersift mark at 10 sizes; it is the application / window icon (set with
  an explicit Windows AppUserModelID so the taskbar does not show python.exe's), the header logo and the dialog title-bar icon.

* **Sidebar** (`ui/sidebar.py`): a vertical `QSplitter` - devices above, `AutomationPanel` (`ui/automation.py`) below. Automation
  buttons are plain dicts in `settings.data["automations"]`; `AutomationRunner` runs each command with `QProcess` (merged
  output, bounded buffer, stop = terminate then kill) so the GUI thread never blocks.

* `ui/context.py` `AppContext` - sessions, `SyncBus`, selection, display mode (live / paused monitoring / recorded),
  focus device, display down-sampling factor. Panels talk to each other only through it.
* `ui/workspace.py` - a tab is a `QMainWindow` of `PanelDock`s. Every dock has a `DockTitleBar` (title, sync selector,
  copy-image, minimize, maximize, menu). **Minimize** hides the dock into a tray strip (its layout slot is kept);
  **maximize** saves `saveState()`, hides the other docks and restores that state afterwards - any structural change
  (add/remove/rearrange/save) restores first, so a maximized layout is never persisted. Presets build rows first and
  columns second and re-apply the size plan once the tab has a size (Qt ignores `resizeDocks` before that).
  **A tab as numbers and as a script**: `WorkspaceTab.panel_rects()` measures the docked, visible cards as `(x, y, w, h)` shares of the area they
  fill and `arrange_panels()` docks them again from such rectangles (`ui/arrangement.py`: `cut_tree` finds the straight cuts, outermost first, each
  cut splits the cell of its first card, then `resizeDocks` with the size plan, applied innermost first: setting the sizes of cards in a nested
  split changes the size of the cell they sit in, so the outer rows and columns are set last). The tab menu's *Export layout as script...*
  (`WorkspaceTabs.export_layout_script`) writes `scripting/layouts.py: tab_script` - `ap.workspace.panel(...)` per card plus `ap.workspace.arrange` -
  and `ap.workspace.layout` / `arrange` / `layout_script` are the same calls for scripts. **A layout kept in its script**: the Scripts card's
  *Layout ▸ Save the tab's layout into this script* (`ScriptsPanel.store_layout`) asks `WorkspaceTabs.store_layout(tab, text)` for the new text and
  swaps only the part that differs in the editor (one undo step); `scripting/layouts.py: store_layout` finds the `workspace.arrange` dict with `ast`
  and rewrites its source span (or adds a call before the first top-level loop), `layout_into` / `layout_into_file` are the script API.
* **Moving a card between tabs** (`DockTitleBar._fill_move_menu`, `PanelDock._drag_tick`, `WorkspaceTabs.move_panel`): with the mouse, Qt does the dragging (a press on the title bar lifts the card:
  it floats); `PanelDock` only watches - a press on its title bar starts a 40 ms poll of the pointer and the left button, a lifted card over a tab header or a standalone window
  (`drop_target`) gets a `DropHint` frame, and letting go there docks the card back and moves it (`_drop_on`); letting go anywhere else is what it always was, and floating
  a card from its menu (no press) is not a drag. Behind both, `WorkspaceTabs.move_panel`: `WorkspaceTab.release_panel` takes a card's dock out of one tab without cleaning the card
  up (no `cleanup()`, no `deleteLater`; the dock's close and duplicate hooks are disconnected) and `adopt_dock` puts it next to the last card of the other tab
  (split vertically for the small read-out cards, as `MainWindow._add_panel` does); tabs still to be filled are filled first (`flush_pending`). The card keeps its id, so a saved
  layout and a script find it where it is now. Script: `workspace.move_panel`.
* **Standalone tabs** (`ui/standalone.py: StandaloneWindow`, `WorkspaceTabs.make_standalone` / `dock_back` / `close_standalone`): the tab menu's *Standalone* removes a
  tab from the tab bar and makes it the central widget of a frameless window built on `ui/framelesswin.py: FramelessChrome` (the header buttons,
  drag, maximize, resize border and rounded corners the main window uses, now shared). `WorkspaceTabs.tabs()` lists the docked tabs and then the
  standalone ones (`docked_tabs()` only the tab bar's), `show_tab` selects or raises, `refresh()` also refreshes the visible windows, `state()` saves a
  standalone tab with `standalone` and `geometry` and `restore()` reopens it; closing the window docks the tab back (nothing is lost), the header
  menu's *Close tab* closes it, and one tab always stays docked. Script: `workspace.standalone`.
* **System tray** (`MainWindow.hide_to_tray` / `restore_from_tray` / `quit_from_tray`): the header's tray button hides the main window only (the standalone tab windows stay; docking one back
  restores the main window) and shows a `QSystemTrayIcon` (a click restores it, its menu has Show / Quit); `quitOnLastWindowClosed` is off while hidden so that a dialog closing meanwhile does
  not end the application. Without a system tray the window is only minimized. The window chrome's resize cursor is one application-wide override owned by one
  window at a time (`framelesswin.show_edge_cursor`): a window gives it up when the pointer enters another one.
* **One definition of a card's settings** (`panels/base.py`): `add_toggle` / `add_state_toggle` / `add_action` / `add_menu_button` declare a setting once;
  the optional toolbar shows it as a button and the card's ⋮ menu lists the same entry (`Panel.fill_options_menu`, called by the title bar after the
  card's own `fill_card_menu`; `fill_all_menu` is both, for tests and scripts - `ap.workspace.card_menu`). `toolbar=False` makes a menu-only entry, `menu_text`
  words it for the menu ("Follow" is the button, "Follow live" the entry), `flat=True` lists a button's menu in the card menu itself. Entries the
  card menu already has (same text) are not repeated, and `tests/test_selection_stats.py` checks every card type: whatever it declared is in its menu.
* **Shared chart pieces** (`ui/chartkit.py`): `SelectionStatsMixin` (Shift+drag selects a window; a `StatsBar`, one dim line per trace, shows min / mean /
  max / σ / pk-pk - the current chart adds charge, the logic chart duty and edges - and *Selection ▸ Statistics of the selection*, *Select what is on
  screen*, *Zoom to the selection*, *Clear the selection* are in every chart's menu); `PlotSelectionMixin` for plots of the last seconds (the band is kept
  in absolute time and slides with the data) and fixed X (`script_plot`); `window_stats` (`analysis/window_stats.py`, also behind `ChannelData.stats` /
  `stats_between` and the Signal Statistics card); `fill_window_menu`, `fill_time_axis_menu` (the Window and Time axis choices of every time chart,
  `TimeAxisPanel` and `PowerChartPanel`) and `fill_device_menu` (the *Device* submenu of the chart, histogram, statistics, eye, scope, scope test, power states and
  LuxProbe cards). `TimeAxisPanel` (series, logic, histogram) declares *Fit*, *Follow live*, *Window*, *Time axis* and *Selection* once, for all of them.
  A card that wants selection statistics implements `selection_window()` and `selection_stat_rows(a, b)` and calls `update_selection_stats()`.
* **Device cards and instruments**: `DevicePanel` (`stats`, `timesel`) lists PPK2 / Arc streams *and* instrument streams; for an instrument it reads one
  channel (`channel`, chosen in the card menu) with `SeriesStream.stats` over `ctx.selection`. The instrument chart publishes its visible range as the
  (non-explicit) selection while it is the active chart, as the current chart does, so the cards follow it before anything is selected.
* **Sync**: `SyncBus` signals (range, cursor, time, window) per group, honouring per-group switches. Charts,
  histogram and logic lanes (`panels/timebase.py`) and the UART log all publish and consume cursor / selected time /
  selected window; NaN means "cleared" (mouse left the card, selection removed).
* **Pinned cards**: device-bound panels (`stats`, `timesel`, `devicectl`, histogram, per-device charts) can be pinned to
  one device (`pinned` in their config) so the sidebar focus does not retarget them.
* **Annotations** (`ui/annotations.py`): text / arrow / ruler shapes stored as `KIND_ANNOTATION` events with
  `data = {shape, y (µA), t2_ns, y2}`; drawn by `ShapeItem` in scene units so they keep their size when zoomed or
  exported. They are ordinary persisted events (recording, Events panel, export).
* **Image export** (`ui/exportimg.py`): graphics views are rendered through the scene (`QWidget.render` of a scaled
  `QGraphicsView` paints only part of it), overlays are painted on top; used by "copy image" and "save PNG".

## Scripting

Python scripts run inside the application on a thread of their own and drive it through `import ampersift` ([SCRIPTING.md](SCRIPTING.md)):
*Tools ▸ Scripts* opens a tab with an editor and a console.

* **The rule: every new feature must also be exposed to scripting - through the `ampersift` module, with documentation and a test.**
  `app/scripting/coverage.py` maps every public method of `SourceManager` and `AppContext`, every scope command and every kind of source to
  the facade call that exposes it (or to a waiver with a reason), and `tests/test_scripting_coverage.py` fails when a feature is missing,
  an entry names a call that does not exist, or `docs/SCRIPTING.md` does not mention a public name. The checklist is in SCRIPTING.md.
* `scripting/runtime.py` (Qt-free): `ScriptRun` executes source on a worker thread with a stop token (`ScriptStopped` is raised once, at
  the next `ampersift` call, `sleep` or `wait_until`; after a grace period it is raised in the thread asynchronously), routes `print` /
  `sys.stderr` of that thread to the run's callback (`_Router` stands in for the standard streams while a run is active), formats failures
  with the script's own frames and line, and carries the `Host`. `scripting/api.py` is the `ampersift` module (aliased in `sys.modules` by
  `install_module()`): a thin facade over `SourceManager` (`devices.py`: one handle class per kind of source), the channel layer
  (`channels.py`), the event store (`events.py`), the sweep engine (`sweep.py`), `Recorder` / `open_recording` (`recording.py`), the export
  functions (`export.py`), the workspace (`workspace.py`), UART rules and profiles. It adds units, names, waiting and error translation, not
  logic, and is Qt-free: the GUI is reached only through `Host.call_gui`. `scripting/host.py` (`QtHost`) posts those calls to the GUI thread
  and `RunBridge` queues a run's output and state changes onto it.
* `ui/script_editor.py` holds the tokenizer / `PythonHighlighter`, the `CodeEditor` and the `ConsoleView`; `ui/panels/scripts.py` the card
  (panel type and tab preset `scripts`; the text and path are in its `to_config`, so they are saved with the layout).
* **Launch modes** (`launch.py`, `runner.py`, `main.py`): `--tab` / `--panel` open the main window with only that tab or card (`MainWindow(start_blank=True)`
  then `show_focus`, `WorkspaceTabs.keep_only`); `--run script.py` is `runner.run_script`: an offscreen `QApplication`, an `AppContext`, a `QtHost` and one
  `ScriptRun` whose output goes to the real stdout / stderr, with exit codes 0 / 1 / 2 / 124 / 130; `--serve` is `runner.serve`, the same without the script.
  `launch.problems` rejects conflicting options before anything starts. `--report FILE` is `runner.write_report`: `analysis/ci_report.py` (pure: `summary`,
  `json_document`, `junit_xml`, `render` picks the format by the extension) turns what `ScriptRun` collected (`cases`, `metrics` - filled by
  `scripting/reporting.py`, the `ampersift.report` facade, which also records the steps of `scopetest.sequence`) into a JUnit or JSON file, and exit code 3 means
  a finished script with a failed case. `--metrics` / `--mqtt` are `launch.publish_specs` (the options turned into the arguments of `publish.start_*`, checked
  before anything starts) and `publish.start_from_specs` (all or none) after the window, `serve` or `run_script` is up.

## Scope automation

`analysis/scope_tests.py` (pure): `Limit` (a measurement key of `scope_measure.MEASUREMENTS`, a channel, optional low / high; `margin()` is the distance to
the nearest bound, `holds()` false for NaN), `parse_limits` (tuples, dicts, a dict of bounds - the one place a user's spelling becomes limits),
`measure_limits(frame, limits)` (one `scope_measure.measure_frame` per channel; a missing channel or a measurement that does not apply fails with a reason),
`LimitTest` (a run: frames and passes, a Welford `Series` per limit, fails, worst margin; `set_limits` keeps the figures of an unchanged limit) and `statistics`.
`scripting/scopetest.py` is the facade: `check` and `stats` capture frames with `Scope.capture` (or take frames you have), `sweep` maps a setting name to
`Scope.set` / `timebase` / `trigger` / `channel_settings` and restores the original value and run state in a `finally`, `log` writes and flushes a CSV row per
frame. `ui/panels/scope_test.py` is the card: frames reach it through the `ScopeStore` listener (queued; `refresh()` measures as many as fit in 30 ms),
a `LimitTest` holds the run, the banner and the table repaint at most every 0.12 s. `analysis/waveform_mask.py` (pure): a `WaveformMask` is an upper and a lower limit
curve over time (volts against seconds from the trigger point) plus keep-out polygons (tested with `eye_mask.inside`); `from_reference` averages frames and
widens the mean by volts, a share of its size, sigmas of the frames and - by dilating the band with a sliding maximum / minimum - seconds, then keeps at most
600 points (the envelope of each stretch); `evaluate` interpolates the limits at the frame's sample times and reports violations, the worst excess, the first
and the worst time and the margin; `MaskRun` keeps a run. The card tests the mask on every frame next to the limits (a frame passes when both hold); the facade is
`scopetest.make_mask` / `mask_check` / `save_mask` / `load_mask`. `scopetest.sequence` runs a list of step dicts (`do` callables, `scope` settings through the
`sweep` setters - all undone in a `finally`, `limits`, `mask`, `kinds`, `plot`) and returns a plain dict; `analysis/report_html.py` renders it as one HTML page with
inline CSS and SVG (every user text escaped, no script, no external file): a summary table, per step the limits, the mask, the statistics and the waveform polyline
(at most 400 points: the min and max of each stretch) over the mask band.

## Power states

`analysis/power_states.py` (pure NumPy; `scripting/power.py` and `ui/panels/power_states.py` are thin users). `find_thresholds` takes the readings of a
window (one per sample, or per pyramid block of a long window - `segments.window_series`, the series `segment_activity` also reads) and finds the
modes of their histogram on a log axis: a Gaussian smoothing a quarter of `min_ratio` wide, local maxima, then neighbouring modes that are closer than
`min_ratio` or not separated by a valley at most half as high as the lower one are merged, and a mode with fewer than `min_share` of the weight or
`MIN_OBSERVATIONS` readings (a lone block on an edge) is dropped; the boundaries are the valleys. `analyze` classifies each reading by the boundaries, absorbs
stays shorter than `min_duration_s` (`segments._enforce_min_duration`), cuts stays at exact sample boundaries (`_refine_boundary`) and takes each stay's
statistics from `PowerStream.stats_idx`; a state no stay survives is dropped and the window re-cut with one boundary fewer. `PowerStates` holds the
states (time, charge, energy shares, visits, dwell times, pooled standard deviation), the stays and the transition counts. `battery_life`, `what_if`
(factors on a state's time or current; with `fixed_cycle` the lowest state absorbs the time change) and `compare` (states paired by closeness of current
within a factor, unmatched ones listed alone, a one-sentence `headline`) work on the SI dicts `to_dict()` gives, which is what scripts and the card
hand around. The card analyses on a `run_task` worker, at most every 1.5 s while the live window moves.

`analysis/event_energy.py` (pure): for each event a window (`pre` before to `post` after, or `until_next`) is read from the stream with
`PowerStream.stats` - the exact mean, peak and charge of its samples - and the net figures subtract a baseline (the lowest power state's mean for `"auto"`);
`summarize` gives mean, spread and total. `analysis/power_cycle.py`: the wake-ups are a run of stays above the lowest state (`wakes_from_periods`, runs closer than
`merge` joined) or the times of events; `cycle_intervals` (period, jitter, a straight-line drift in ppm) and `analyze_cycles` (per-cycle charge / peak / active time,
and the average cycle on `bins` points, read from the pyramid with `query_envelope` so a long window stays cheap) - fewer than 3 wake-ups, or a period under 20
samples, is not a cycle. `scripting/power.py: battery_runtime` hands the mean, the highest peak and the cycle-to-cycle spread of such an analysis to
`battery.BatteryEngine.estimate` (a `LoadProfile`) with the model from `Library`, so a script gets the estimate of the Battery Simulation tab.

## Capture rules

"When this happens, capture the scope" (*Tools ▸ Capture on event*, `ampersift.captures`). Three layers, so that the decision is testable without Qt:

* `analysis/capture_rules.py` (pure): `CaptureRule` (validation in `problems()`), `RuleState`, and the state machines - `feed_channel` (a channel's
  min / max envelope leaves the window `below .. above` for `hold_s`; fires once per excursion, holdoff and `max_fires` applied at the start of the
  excursion) and `feed_event` / `matches_event` (a capture marker carries `DATA_KEY`, so a rule never fires on a marker a rule made).
* `ui/capture.py`: `CaptureRunner` (`ctx.captures`, saved in `settings["capture_rules"]`): a 50 ms `QTimer` on the GUI thread reads what arrived since
  the last look (`ChannelData.window_full`, the envelope, only readings after the last one seen) and the events its `EventStore` listener queued from
  any thread; when a rule fires it runs `ampersift.captures.fire` on a `ScriptRun` of its own (auto-connect off), so the capture can wait for frames
  without blocking the GUI. `ui/capture_dialog.py` is the dialog (rules table, history; changes apply at once).
* `scripting/captures.py`: the facade, and the capture itself (`fire`: arm the scope, wait for the frames, `export.frame` each, add the marker, restore
  the scope's run state). It writes the history entry, so a rule fired by hand from a script is in the history too.

## Control API

`app/control/` serves the `ampersift` module to other programs over a WebSocket ([CONTROL_API.md](CONTROL_API.md)); it adds transport, not features.

* `wsproto.py` is a stdlib RFC 6455 implementation (server and client, no extensions, optional TLS); `codec.py` turns results into JSON (`$ndarray`,
  `$frame`, `$handle`, `$bytes`) and back, and keeps the handles of a connection (`Encoder`, `identity()`, `members()`).
* `rpc.py`: `Session` is one connection - JSON-RPC dispatch to the facade functions (`ampersift.devices`, `workspace.panel` ...) or to the methods and
  properties of a handle (`@7.measure`), subscriptions (`channel`, `events`, `frame`), remote scripts (`RemoteRun` / `ScriptRun`) and read-only mode.
  Every call runs as a `RemoteRun` on a worker thread, so GUI work goes through `Host.call_gui` exactly as for a script and a closed connection stops it.
* `server.py` (`ControlServer`): listener, token / origin / lockout checks, limits. `client.py` is the Python client. `start_control(host, options)` in
  `__init__.py` is what the window (*Tools ▸ Remote control*, `MainWindow.start_api`), `--api` and `--serve` call.
* **A new facade function or method needs no API work** - it is reachable as it is. Whether it is allowed to a read-only connection is decided by the
  names in `READ_FUNCTIONS` / `READ_METHODS` (`rpc.py`); an unlisted name is refused to read-only connections.

## Publishing

`app/publish/` sends the application's numbers to other systems; like the control API it adds transport, not features. `collector.py` takes one `Snapshot` on the GUI
thread (`collect(ctx)`: the newest value of every live channel - `ChannelData.latest` - the state of each source from its health, counters, event counts, capture
firings) and renders it: `prometheus_text` (text exposition 0.0.4, `# HELP` / `# TYPE` once per metric, labels escaped) and `mqtt_messages` (topic levels made safe
by `topic_part`). `prometheus.py: MetricsServer` is a `ThreadingHTTPServer` (`/metrics`, `/health`, an optional bearer token compared in constant time, a token
required for anything but loopback) that asks the GUI thread for the snapshot with `Host.call_gui`. `mqtt.py` is a small MQTT 3.1.1 client written against the
specification - CONNECT with a last will, PUBLISH at QoS 0 / 1, PINGREQ, optional TLS, no library - and `MqttPublisher`, the thread that publishes a snapshot every
interval, the events its `EventStore` listener queued and each capture-history entry that finished, reconnecting with a pause that doubles up to 30 s; messages that
cannot be sent are dropped and counted. `__init__.py` keeps the running publishers on `ctx.publishers` (`start_prometheus`, `start_mqtt`, `running`, `stop`;
`AppContext.shutdown` stops them) and `scripting/publishing.py` is the `ampersift.publish` facade. The tests (`tests/test_publish.py`) talk to a fake broker and
scrape the endpoint over real HTTP while the Qt loop runs.

## First-run checklist

`ui/getting_started.py`: `STEPS` are `Step(key, title, hint, done(ctx, win), action, optional)`; `done` looks at what the application has (a source in `ctx.manager.specs`, a
connected state or delivered samples from the source health, a marker in the live events, `ctx.recorder`, a Scripts card in some tab or `ctx.script_host`, a running publisher
or control API) - the list is ticked by state, not by clicks - and `status(ctx, win)` saves a step the first time it turns done in `prefs["getting_started"]`, so it stays done
after a restart. `GettingStartedDialog` is a non-modal window refreshed every 0.8 s while visible with a button per step (`do(key)` calls the window's own actions);
`MainWindow.maybe_show_getting_started` (called from `main.run` 0.7 s after the window is up, not for `--simulate`, `--headless`, `--tab`, `--panel`) opens it when `should_open` - no source and not
switched off. `scripting/workspace.py: getting_started` is the facade.

## Unattended running and the client package

`app/unattended.py` (one `Unattended` per context, `ctx.unattended`, one `QTimer` on the GUI thread) holds two helpers whose decisions are methods with a clock argument:
`RollingRecorder` (start a recording, roll it over after `every_s`, restart one that failed - at most every 30 s - and leave one that somebody stopped; `prune` deletes only
folders named in `.rolling-<name>.json` of the recordings directory, only direct children, never a symlink, only with `manifest.json` `status` `complete`, so a name in
that file cannot reach anything else) and `Reconnector` (a source in the `error` state that connects at start or was up in this process is connected again at the given
pace; `idle` is a deliberate disconnect and left alone). `scripting/unattending.py` is the `ampersift.unattended` facade and `runner.serve` starts them for `--record` /
`--reconnect`. `clients/python/` is the installable `ampersift-client`: its `client.py` and `wsproto.py` are copies of `app/control/` (`tools/sync_client.py`, checked by
`tests/test_client_package.py`, which also builds the wheel and drives a `--serve` process from a program that has only the package). `docs/INTEGRATION.md` and
`examples/integration/` are checked against the code by `tests/test_integration_files.py` (metric names, topics, the option lines).

## Extension points

* **Scripting**: every new feature must also be exposed to scripting (see above and [SCRIPTING.md](SCRIPTING.md)): a method of the device
  class in `scripting/devices.py` or a function of the namespace that fits, an entry in `scripting/coverage.py`, documentation, a test. The
  [control API](CONTROL_API.md) then serves it too; add its name to `READ_FUNCTIONS` / `READ_METHODS` in `control/rpc.py` if it only looks.
* **New hardware**: implement a transport (`open / read_available / close / make_decoder` for power,
  `open / read / close` for UART) in `devices/transports.py`; nothing else changes. A new oscilloscope implements
  `devices/scope.py: ScopeDevice` and is chosen in `make_scope`. Its calls are exposed to scripting through `SourceManager` (a new kind of
  source also needs a device class in `scripting/devices.py`).
* **Vision decoders and cameras**: `luxprobe.register_decoder` (a `Decoder` subclass; see [LUXPROBE.md](LUXPROBE.md#writing-a-decoder)) and `luxprobe.register_source` (a `FrameSource`);
  a camera that needs Qt or an optional package goes in `devices/luxprobe_sources.py` so that the core stays free of both.
* **Protocol decoders**: `analysis/decoders.register_decoder(name, description, params)`; the Events panel lists them.
  A reference async-UART decoder is included.
* **External events**: CSV import and a localhost UDP listener (`analysis/external.py`).
* **Recording format**: versioned; see [RECORDING_FORMAT.md](RECORDING_FORMAT.md).
