# Hardware validation

What has been run against real hardware, what it showed, and what has **not** been tested. Reproduce with
[`tools/hw_validate.py`](../tools/hw_validate.py) (ports, calibration, rate, decoder),
[`tools/hw_app_check.py`](../tools/hw_app_check.py) (backend stack, no UI) and
[`tools/hw_ui_check.py`](../tools/hw_ui_check.py) (the whole application with its UI, offscreen).

## Setup

* One **Nordic PPK2** (USB `1915:C00A`, hardware id 15732, factory calibration flag `0`) on Windows 11, Python 3.13,
  `ppk2-api` 0.9.2, `pyserial` 3.5.
* The device enumerates as **two serial interfaces with the same USB serial number**: `COM4` ("nRF Connect USB CDC
  ACM", the one `PPK2_API.list_devices()` recognises) and `COM5` ("USB Serial Device"). All tests used `COM4`.
* **Ampere-meter mode, nothing connected to the DUT side** (idle current only), read-only: no source voltage was
  driven and DUT power was never switched. Connecting switches the PPK2 into ampere mode and sets the library's
  reference voltage.
* No target board, no UART loopback and no second PPK2 were attached. Two other unidentified USB serial devices on the
  machine (`COM6`, `COM7`) were not opened.

## Results

| Check | Result |
|---|---|
| Open + read calibration (`get_modifiers`) | PASS - 0.36 s |
| Byte stream is a whole number of 4-byte frames | PASS (the device sends fixed **512-sample / 2 KB** packets) |
| Sample rate | PASS - 99.87 / 99.95 / 99.97 kSa/s over 8 / 12 / 20 s; 99.89 kSa/s over a 180 s run |
| **numpy decoder == stock `ppk2-api` `get_samples`, on real captured bytes** | PASS - max relative difference 4.5e-8, logic bytes identical (also verified sample-for-sample on synthetic data with random calibrations, `tests/test_ppk2_decode.py`) |
| **6-bit sample counter (bits 18-23)** | PRESENT - 1,999,359 of 1,999,359 consecutive differences were exactly 1 over a 20 s capture; the decoder's auto-verification reports `verified` |
| Logic inputs D0-D7 | decoded; all eight read 0 (pins floating/idle) - *not* exercised with real signals |
| Measurement ranges | all samples in range 0 (idle) |
| Idle current | mean ≈ 0.2 µA, std ≈ 0.1-0.24 µA (depending on averaging), **28 % of samples negative** (min ≈ -1.0 µA) |
| Timing-inferred sample loss after the start-up transient | none (0 events in 12 s and 180 s runs) |
| Whole application stack: `SourceManager` → worker → `PowerStream` → `Recorder` → reopen → analysis | PASS - 15 s and 180 s runs |
| 180 s soak | 18,003,968 samples recorded, **0 dropped (exact or estimated)**, 1 run, queue stayed at 0 %, pyramid statistics equal numpy on the raw samples (mean diff 3e-17), decimated envelope min/max equal raw min/max |
| UI with the real device (headless render) | PASS - trace, log axis with negative samples clipped at 1 nA, statistics panel |
| Clean shutdown | PASS - no worker threads left |

## Hardware facts the design relies on

1. **Start-up backlog.** For roughly the first 1.5 s after connecting the host reads slower than the device produces;
   the arrival offset climbs from ~385 ms to ~677 ms and drains back to ~368 ms by ~2 s. Timing-based loss detection
   therefore has a 4 s warm-up and a 3 s, 50 ms persistence rule (the measured profile is replayed in
   `tests/test_clock_sync.py`). Timestamps in the first ~2 s may be up to ~15-20 ms late.
2. **The sample counter cannot see whole-packet loss.** Packets are 512 samples (a multiple of the counter's 64), so a
   lost packet leaves the counter looking normal. Timing detects large losses; the counter gives exact counts for
   smaller gaps.
3. **Negative currents are normal** (noise around zero). Statistics include them; the log axis clips at 1 nA.
4. **Idle noise looks bimodal on a log scale.** The sleep/active detector therefore also requires the two classes to be
   separated by ≥ 8 robust standard deviations (a test covers zero-mean noise like this capture).
5. The numpy decoder and the library agree on real data; the sample counter, which the library does not expose,
   exists on this firmware.

## Whole application under UI load (real PPK2)

`tools/hw_ui_check.py` runs the complete application offscreen against the PPK2 on COM4 (ampere mode, read-only) with
recording on, in several layouts. The PPK2 has no flow control, so the host must drain its USB buffer continuously;
the serial reader therefore runs in its **own process** (`app/devices/proc_reader.py`), which has its own GIL and does
nothing but `read → timestamp (perf_counter_ns) → forward`. The UI refresh rate adapts to what the display can paint.

| Run (real PPK2, ampere, 20-40 s, recording on) | rate | loss |
|---|---|---|
| backend only (`hw_app_check.py`, no UI) | 100.1 kSa/s | none |
| dashboard, default layout | 100.0 kSa/s | 0 exact, 0 estimated |
| device tab / `Devices` tab / 2560x1400 window | 100.0 kSa/s (3 × 30 s) | 0 exact, 0 estimated |

Three connect / disconnect cycles on the real device: the reader process exits every time and no process is left behind.
The calibration read stops the stream, drains the line and retries up to 5 times, so it also succeeds when another
session left the device streaming.

Limits of this measurement: offscreen rendering on the development machine, one PPK2, ampere mode. On a very slow
display (for example a remote-desktop session) the UI itself becomes sluggish; the refresh rate adapts down, the
acquisition does not depend on it.

## Cross-check against Nordic's Power Profiler source

The measurement path was compared with `src/device/serialDevice.ts`, `abstractDevice.ts` and `constants.ts` of
<https://github.com/NordicSemiconductor/pc-nrfconnect-ppk>, and with the installed `ppk2-api` library.

| Item | Nordic's app | This project | Result |
|---|---|---|---|
| Frame | little-endian uint32: ADC bits 0-13 (x4), range 14-16, counter 18-23, logic 24-31 | same | identical |
| Current | `r = (adc - O) * adcMult / R`, `I = UG * (r * (GS * r + GI) + S * Vdd/1000 + I)`, `* 1e6` = uA | same (`adcMult = 1.8/163840`) | identical on real data to 1e-9 (library) / 2e-4 uA (float32 output) |
| Spike filter | alpha 0.18 / 0.06, 3 samples after a range switch, "previous average for the first two samples of range 4" | same | identical on 5 synthetic range-switching streams, also across random chunk boundaries |
| Supply voltage in the formula | `currentVdd`, updated with every regulator command | `Calibration.vdd_mv`, updated with every `set_source_voltage` | identical behaviour |
| Calibration text | lower-cased, `-nan` -> null, every modifier `value \|\| default` (null, NaN and 0 fall back to the default) | same rule (`Calibration.from_modifiers` / `from_metadata_text`); the replaced values are listed in the device info | identical rule (the library keeps NaN / 0, which would poison every sample of that range) |
| Range field 5..7 (corrupt frame) | indexes a missing modifier -> NaN sample | clamped to range 4 (as the library does) | differs on purpose, only for corrupt frames |
| Regulator command | `[0x0d, mV >> 8, mV & 0xff]` | the library's `_convert_source_voltage` | identical bytes for all 4,201 values 800..5000 mV; all command opcodes identical |
| Loss detection | counter mismatch must persist 5 samples, then reports `((counter - expected + 63) & 63)`, discards the 5 held samples | gap = `(delta - 1) & 63` at the first mismatching sample, no sample is discarded | differs on purpose (exact, keeps the timeline); neither sees a lost multiple of 64 samples |

Real data used by `tests/test_nordic_parity.py`: `tests/data/ppk2_real_metadata.txt` (this unit's calibration text) and
`tests/data/ppk2_real_idle.bin` (40,000 idle samples in ampere mode). Facts about the unit: it reports `Calibrated: 0`
and `VDD: 3300`, has no `-nan` and no zero calibration entries (so no value is replaced), `GS0 = 1e-19` (tiny but
non-zero, kept), and it reported `mode: 2` (source) before the application set ampere mode. The application sets ampere
mode on every connect, so nothing is driven while measuring, but a unit last used in the nRF Connect app may still be
powering its output pins until it is connected here. The idle samples are all range 0, a few hundred nA of noise of both
signs; **range switching on real hardware was not exercised** (no load attached) - it is verified on synthetic frames.

## Hantek 6022BE on real hardware (2026-10-20)

One physical **Hantek 6022BE** on Windows 11, Python 3.13, the bundled sigrok firmware
(`fx2lafw-hantek-6022be.fw`, `app/assets/firmware/hantek`), the driver stack
`usbnative.py` (WinUSB via ctypes) → `fx2.py` (firmware upload) → `hantek6022.py`. The
two-identity WinUSB setup through Zadig is documented with the observed system state in
[HANTEK_WINUSB_SETUP.md](HANTEK_WINUSB_SETUP.md); `tools/hw_hantek.py` was used as the
official check (`--list`, then the full run: **30 of 30 frames** at 500 kSa/s) and a
driver-level feature sweep exercised the rest. No other program held the scope.

| Check | Result |
|---|---|
| Two-identity driver install (WinUSB via Zadig for `04B4:6022` and, after the firmware loaded, `1D50:608E`) | PASS - both found bound afterwards (verified via registry `Service` values and the backend's interface path) |
| Firmware upload (0xA0 write + read-back verify), re-enumeration to `1D50:608E` | PASS - "firmware already running" on the warm reconnect; automatic upload on cold identity exercised |
| Device identity (bcdDevice) | PASS - 0x0001 = 6022BE |
| Sample rates: 16 / 8 / 4 / 2 / 1 MSa/s, 500 / 200 / 100 / 50 / 10 kSa/s | PASS - each delivered at the exact rate named in the table, 5000-sample frames, both channels interleaved |
| 1 kSa/s (decimation 100) | PASS - frame at 10.0 s (auto sweep waits 2 × frame time without a trigger, by design); buffer at exactly 1000 Sa/s |
| 100 Sa/s (decimation 1000) | PASS after the force fix - frame at 50.01 s from a 100 kSa/s stream; mean of 1000 ADC pairs (CH1 0.951..0.957 V on a stable input) |
| Vertical ranges 10 / 5 / 2 / 1 / 0.5 / 0.2 V (gain codes 1, 2, 5, 10 + software zoom) | PASS - all six applied and acquired |
| Probes x1 / x10 | PASS - software-based scale only (no probe detection on this hardware) |
| Trigger: edge rise / fall, CH1 and CH2, sweep auto / normal / once | PASS - "normal" waits with an unsatisfiable level; "once" delivers one frame and stops |
| **Force trigger - bug found and fixed** | the first acquire after `apply()` started the stream and `_reset_acq()` wiped the pending `_force` flag: force silently ignored when the stream was stopped. Fixed in `hantek6022.py` (`_start_stream` keeps a pending force); regression run: force right after apply delivers in 0.03 s |
| Roll mode | PASS - continuous chunks at 1 kSa/s, timestamps continuous across chunks |
| Autoset | PASS - picked 1 MSa/s, range, CH1 trigger at the signal's mid level |
| Zero calibration (runtime, writes nothing) | ran; 8 zero values (3 gains x 2 channels) measured; factory EEPROM zero not applicable with the sigrok firmware |
| EEPROM read (0xA2) | the sigrok firmware **refuses with STALL** (correctly reported) - needs Hantek's own / OpenHantek firmware |
| Refused features | MULTI port refused clearly; peak detect rejected by the settings layer (ValueError, as profiled) |
| `tools/hw_hantek.py --model hantek6022be --timebase 0.001 --range 10 --probe 1 --frames 30` | PASS - 30 of 30 frames at 500 kSa/s |

Not exercised on this unit: the 10 Sa/s and below end of the decimation table (the same
code path as 100 Sa/s, but the 5000-sample frame would take 500 s of averaging), the
OpenHantek firmware family (rate codes), the EEPROM read, a second simultaneous scope,
the packaged exe with a real scope, and the analogue accuracy of the front end beyond the
nominal gain/zero (a trimmed calibration remains open).

## Not tested on hardware (PPK2-focused; covered by simulation / unit tests only)

* **Programmable output voltage (Sweep card) and every other source-mode command** (`set_source_voltage`,
  `toggle_DUT_power`): tested with the simulator, a fake serial API and the reader process only.
* **Source-meter mode, DUT power on/off at connect/disconnect** (this drives voltage onto the DUT - run deliberately).
* **Two or more PPK2s simultaneously** and **a real unplug / re-plug**: `hw_validate.py --unplug-test` automates the
  check (device detected as failed, others unaffected, automatic reconnect); the same behaviour is verified with
  simulated devices.
* **Real UART**: serial settings, partial-line flush, adapter latency, reconnect after unplug; use
  `hw_validate.py --uart COMx`.
* Logic inputs with real signals; long runs beyond 3 minutes; other firmware versions (the counter bits are
  auto-verified at runtime and the application degrades to timing-only loss detection when they are absent).
* The packaged `Ampersift.exe` against a real PPK2 (it is verified headless with the simulator).
* **The Qoitech Otii Arc / Arc Pro**: neither the Otii application, its Automation Toolbox licence nor an Arc was available. The
  application-path driver (`app/devices/otii.py`) uses the calls documented for the `otii-tcp-client` package and is exercised against a
  simulated Otii and a stand-in for the package (`tests/test_otii.py`). The two native connections (`app/devices/otii_direct.py`, the
  vendored Otii 2 serial driver and the Otii 3 `otii_core.exe` console client) are exercised against a fake Arc serial driver and a fake
  `otii_core.exe` (`tests/test_otii_native.py`); the Otii 3 core path was additionally run against the **real `otii_core.exe`** (3.0, from
  the reference toolkit) driving its built-in Arc-simulator and Simulator devices, which produced a sample-exact 4 kSa/s train
  (connect ~1.3 s; the live window then feeds ~90 sample updates/s with a ~12 ms cadence). Unverified:
  that `get_last_recording()` returns the running recording right after
  `start_recording()`, that `get_channel_data_count` / `get_channel_data` serve the samples of a recording that is still running (Qoitech's
  forum says data can be read during a recording but not streamed), the real delivery latency, behaviour at 1000 / 2000 Sa/s and in high range,
  and what happens when the output is off; on the native paths, the real `otii_core.exe` against Arc / Ace hardware and Arc serial traffic,
  and the Arc's real `supported_sample_rates`.
  The **target's UART log** capture is unverified on both native paths: the Otii 3 side was exercised against the real `otii_core.exe`
  (companion `Uart` device found, `rx` measurement added and armed, the full-rate 4 kSa/s train confirmed to keep flowing with the log view
  bound, no errors), but its simulator produces no UART traffic, so no real `log_view` event was ever seen; the Otii 2 side relies on the
  `rx` group in the `d:` stream, whose received-data framing is **not documented** (`ARC_PROTOCOL.md`, open items). Both need one run with a
  target actually printing on the Arc's UART.
* **The OWON XDM1041 multimeter and SPE6053 power supply**: neither was available. The multimeter's commands (`*IDN?`,
  `CONFigure…`, `RATE`, `FUNCtion?`, `MEAS1?`) follow OWON's "XDM1041 & XDM2041 Digital Multimeter Programming Manual"; the
  supply's (`VOLT`, `CURR`, `OUTP`, `MEAS:ALL?`, `VOLT?`, `CURR?`, `OUTP?`) are the set reported working on the same-family SPE6103
  (USB serial 115200 8N1, lines end with LF) and have not been checked against an SPE6053 or its manual. Both drivers are exercised
  against simulated SCPI links only (`tests/test_instruments.py`): parsing, command sequences, reconnect, recording. Reading speed,
  overload values, behaviour of the supply while its output is on, and the real serial timing are unverified.
* **The Korad KD3005P power supply**: not available. The driver (`app/devices/korad.py`) uses the Korad "KA-series" command syntax
  (`*IDN?`, `VSET1:`, `ISET1:`, `VOUT1?`, `IOUT1?`, `OUT1` / `OUT0`, `STATUS?`; commands without line terminator, replies without
  terminator, about 60 ms between commands). The baud rate (9600 assumed) and the exact reply formats are unconfirmed; the driver is
  exercised against `SimKoradLink` only (`tests/test_instruments_more.py`).
* **The East Tester ETP3005A power supply (ETP3000A series)**: not available. The driver (`app/devices/east_tester.py`) uses the commands of the
  manufacturer's "Programmable DC power supply SCPI communication protocol documentation" (`*IDN?`, `SOUR:VOLT` / `SOUR:CURR` and their
  queries, `READ:ALL?`, `READ:SPEV?`, `READ:SPEI?`; RS-232 9600 8N1, LF-terminated) and the ETP3000A user manual (no output switch: the output
  is live while the supply is powered). The documents give no reply examples and no units, and do not say whether set commands are
  answered, so replies are parsed tolerantly and an unexpected one is an error quoting it. Unverified: the reply formats and units, whether
  set commands are answered, the 0.2 s command gap, the `*IDN?` text, the RS-232 wiring of a USB-RS232 adapter. Tested against `SimEtpLink`
  and a fake serial port only (`tests/test_etp.py`); `python tools/hw_instruments.py --etp COMx --show-frames` (reads only) prints every
  command and reply on yours.
* **The Keithley DMM6500 multimeter**: tried over LAN (raw socket, port 5025) on one meter, firmware 1.7.11b, in its TSP command set (the
  default as delivered): `dmm.measure.read()`, function, auto range, NPLC and the error queue work, and the source stays connected. The SCPI
  spellings (`:SENS:FUNC`, `:SENS:<fn>:RANG`, `:SENS:<fn>:NPLC`, `:READ?`, `:SYST:ERR?`, from public documentation) and VISA (`pyvisa`)
  were not tried. The range lists, four-wire resistance ranges, the TSP spelling of functions other than DC current and reading speed
  are unverified; tests use `SimDmmLink` (either command set), a fake socket and a fake `pyvisa`.
* **The UNI-T UTG932E function generator**: not available. The driver speaks the command set of UNI-T's "UTG Series Programmable Signal Source"
  programming manual (`:CHANnel<n>:BASE:WAVe`, `:BASE:FREQuency`, `:OUTPut`, modulation and sweep, `:SYSTem:CYMometer` ...) and is tested against
  `SimUtgLink` only (`tests/test_funcgen.py`, `tests/test_funcgen_ui.py`). Unverified: whether the USB port shows up as a serial port (and its baud
  rate) or as USB-TMC on your unit, the `*IDN?` text, the reply formats, that a rejected value is silently ignored (the manual has no error queue), the
  highest frequency per waveform (datasheet values), the counter and sweep behaviour, and the arbitrary-waveform commands (not implemented: the file
  format is not in the manual). Connecting only reads; the first thing worth trying is to connect, press *Read settings* and compare the card with the
  generator's screen, then change one setting at a time with the output off.
* **The Mini-Circuits RC4DAT / RC8DAT attenuators** (the whole family, 4 or 8 channels): not available. The driver
  (`app/devices/attenuator.py`) follows the "RC4DAT programming
  manual" of 10 Aug 2021 as far as it is known (HTTP `GET /:MN?`, `:SN?`, `:ATT?`, `:CHAN:<n>:SETATT:<dB>`, `:SetAttPerChan:<ch>:<dB>_...`, answer `1` on
  success); the answer formats of `:ATT?`, the model names the devices report, `:SetAttPerChan` on each model's firmware and the behaviour at the
  0.25 dB / 0.05 dB steps are unverified. Tested against `SimAttLink` for every model of the table only.
  `python tools/hw_instruments.py --korad COMx` / `--dmm6500 HOST` / `--attenuator HOST` check yours (reads only; `--att-test` sets channel 4
  to 20 dB and back).
* **The Vötsch VT 4002 climate chamber**: not available. The driver (`app/devices/vt4002.py`) follows Appendix A "ASCII protocol" of the
  Vötsch "Operating instructions VT 4002, VT 4004, VT 7004" (frames `$00I`, `$00E`, `$00F`, `$00Q`, 9600 baud 8N1 by default) and two
  community drivers (Embida/pyVT4002, t2ft/VTSimple, the latter written against a real VT 4002), not tried on a real chamber. The
  reply layout differs between chamber configurations (the manual's example has 5 analog pairs and 16 digital bits, VTSimple sees 7
  pairs and 32 bits), so replies are parsed generically; the digital bit meanings (start bit 1, alarm bit 2, Temper bit 3), the frame
  the application builds for a write (as many nominals as the chamber reports, digital block as read with the inputs zeroed, Temper
  on, start bit as read), the error text format of `F`, the reply to `Q`, the setpoint limits and the real response times are
  unverified. Tests use `SimVt4002Link`, the manual's example frames and a fake serial port (`tests/test_chamber.py`).
  `python tools/hw_instruments.py --chamber COMx [--show-frames]` checks yours (reads only; `--chamber-test` writes the setpoint to
  the current actual temperature rounded and back, keeping the start bit as it is).
* **The OWON VDS1022 / VDS1022I oscilloscope**: not available. The driver (`app/devices/scope.py: Vds1022Device`) uses the public API
  of the user-installed `vds1022` package (florentbr/OWON-VDS1022) and is exercised against a stand-in for that package and the
  simulated scope only (`tests/test_scope_core.py`). Unverified: everything that depends on the real scope and package - the firmware
  upload, the frame timing taken from `Frames.clock`, aborting a frame that waits for a trigger with `stop()`, switching a channel
  off through the package's `on` list, trigger conditions, roll-mode speed and errors, autoset and calibration results, the MULTI
  output levels, the sample rate at the slowest timebases. `python tools/hw_scope.py --firmware <file or folder>` checks yours
  (reads only: applies safe settings and fetches frames; `--autoset`, `--save-flash FILE` (reads the flash), `--calibrate` (asks
  first; probes disconnected)).
* **LuxProbe with a real camera and real displays**: everything was exercised on a virtual panel seen through a virtual camera (tilt, noise, a lighting gradient, a reflection, a scanned
  display), fake camera back ends and the simulated device; a real camera was never opened. Unverified: the Qt camera in a real session (formats, exposure lock, permissions), the OpenCV
  camera and video paths and the OpenCV speed-up, Tesseract and an ONNX text model, the built-in digit network on real displays and photographs (it was trained on drawn digits only: glare, glass, real fonts, colour casts, fixed patterns of real LCD segments), a real digit / pointer model
  file for the neural decoders (its input scaling and colour order, the order of the sine and cosine of `ana-cont`), and above all the decoders on real equipment (segment geometry, fonts, glass, colour casts, the
  plane proportions of a real panel). `python tools/hw_luxprobe.py --list` shows the cameras Qt knows without opening any; `--camera NAME --profile FILE [--save shot.png]` opens
  one, reads pictures and prints every region's reading (nothing is written to any device; `--picture FILE` or `--simulate` test a profile or the script itself).
* **The newer analysis, scope-test, publishing and unattended features on real instruments**: power states, the duty cycle, the energy per UART event, the battery runtime,
  the waveform mask and limit tests, the HTML test report, capture rules that decode a message, the Prometheus and MQTT publishers, the rolling recording and the reconnect
  watchdog were tested against simulated sources, a fake MQTT broker and real HTTP only. Unverified: how the state finder behaves on the current of a real device (it was tuned
  on the simulated firmware scenario), the mask tolerances on a real signal's jitter and noise, the decode rules on a real UART / I2C signal, a real broker (and TLS to one),
  and a recording that rolls over on real disks over days. `python tools/hw_features.py --ppk "<source>" --scope "<source>" --publish [--mqtt-broker HOST] --record` checks yours
  (reads only: it never switches an output on, changes a voltage, writes a flash or changes a scope's settings; `--list` first shows the saved sources; `--simulate` runs the
  same checks against simulated sources to test the script itself).
